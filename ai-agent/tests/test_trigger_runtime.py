"""AgentCore SDK envelope and notification behavior, all clients are fakes."""
import json
import os
from io import BytesIO
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trigger.runtime import Runtime, parse_findings


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"AWS_REGION": "us-east-1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.runtime = Runtime.__new__(Runtime)
        self.runtime.ac = MagicMock()
        self.runtime.harness = MagicMock(HARNESS_ID="arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/test")
        self.runtime.harness._resolve_grade.return_value = "silver"
        self.runtime.ac.build_target_context.return_value = {"identifier": "db"}
        self.runtime.ac.should_cross_review.return_value = False
        self.runtime.ac.cross_review_blocks_automation.side_effect = lambda cr: bool(cr and cr.get("status") != "consensus")
        self.runtime.ac.verify_primary_model_configuration.return_value = {"status": "undeclared", "message": "no remote binding evidence"}
        self.runtime.model = {"primary_model_id": "anthropic.test"}
        self.runtime.control = MagicMock()
        self.runtime.control.get_agent_runtime_endpoint.return_value = {"status":"READY", "liveVersion":"2", "targetVersion":"2"}
        self.runtime.control.get_agent_runtime.return_value = {"environmentVariables": {"OPERATION_MODE": "report_only"}}
        self.runtime.client = MagicMock()
        # 분석마다 새 client 를 만들므로 팩토리가 위 mock 을 돌려준다.
        self.runtime._boto3 = MagicMock()
        self.runtime._boto3.client.return_value = self.runtime.client
        self.runtime._Config = MagicMock(side_effect=lambda **kw: kw)
        self.runtime.sns = MagicMock()
        self.runtime.topic = "arn:aws:sns:us-east-1:111111111111:report"
        # _agentcore_ready=True 는 지연 초기화를 건너뛰어 위 fake control/model 을 보존한다.
        self.runtime._agentcore_ready = True
        self.target = {"server_id": "111111111111/us-east-1/db", "db_identifier": "db"}
        self.summary = {"job_id": "a" * 64, "raw_ref": {"start": 1, "end": 10}}
        self.output = json.dumps({"findings": [{"issue_key": "cpu", "severity": "warning", "recommendation": "inspect"}], "summary": "high"})

    def response(self, body=None, content_type="application/json"):
        stream = BytesIO((body if body is not None else self.output).encode())
        self.runtime.client.invoke_agent_runtime.return_value = {"response": stream, "contentType": content_type}
        return stream

    def test_direct_sdk_payload_context_report_only_and_stream_close(self):
        stream = self.response()
        result = self.runtime.analyze(self.target, self.summary)
        args = self.runtime.client.invoke_agent_runtime.call_args.kwargs
        payload = json.loads(json.loads(args["payload"])["text"])
        self.assertEqual(payload["mode"], "report_only")
        self.assertEqual(payload["server_id"], self.target["server_id"])
        self.assertEqual(payload["collection_interval"]["raw_ref"]["start"], 1)
        self.assertEqual(len(args["runtimeSessionId"]), 64)
        self.assertTrue(stream.closed)
        self.assertIsNotNone(result["fingerprint"])
        self.runtime.ac.cross_review.assert_not_called()
        self.runtime.sns.publish.assert_not_called()

    def test_model_binding_mismatch_blocks_invocation(self):
        self.runtime.ac.verify_primary_model_configuration.return_value = {"status": "declared_mismatch", "message": "model mismatch"}
        with self.assertRaisesRegex(RuntimeError, "model mismatch"):
            self.runtime.analyze(self.target, self.summary)
        self.runtime.client.invoke_agent_runtime.assert_not_called()

    def test_model_verification_limitation_is_preserved(self):
        self.response()
        result = self.runtime.analyze(self.target, self.summary)
        self.assertEqual(result["primary_model_verification"]["status"], "undeclared")
        self.runtime.ac.verify_primary_model_configuration.assert_called_once_with(
            "anthropic.test", self.runtime.control.get_agent_runtime.return_value["environmentVariables"])

    def test_cross_review_exception_uses_incomplete_failure_contract(self):
        self.runtime.ac.should_cross_review.return_value = True
        self.runtime.ac.cross_review.side_effect = TimeoutError("test timeout")
        self.runtime.ac.cross_review_failure.return_value = {"status": "incomplete", "requires_human": True}
        self.response()
        result = self.runtime.analyze(self.target, self.summary)
        self.assertEqual(result["cross_review"]["status"], "incomplete")
        self.assertTrue(result["cross_review"]["requires_human"])
        self.runtime.ac.cross_review_failure.assert_called_once_with("test timeout")

    def test_sse_single_data_payload(self):
        self.response("data: " + self.output + "\n\ndata: [DONE]\n", "text/event-stream")
        self.assertIsNotNone(self.runtime.analyze(self.target, self.summary)["fingerprint"])

    def test_remote_auto_execute_or_missing_mode_blocks_before_invocation(self):
        for mode in ("auto_execute", "", None):
            self.runtime.control.get_agent_runtime.return_value = {"environmentVariables": {"OPERATION_MODE": mode}}
            with self.assertRaises(RuntimeError): self.runtime.analyze(self.target, self.summary)
        self.runtime.client.invoke_agent_runtime.assert_not_called()

    def test_verified_version_matches_default_live_endpoint(self):
        self.response()
        self.runtime.analyze(self.target, self.summary)
        self.runtime.control.get_agent_runtime.assert_called_once_with(agentRuntimeId="test", agentRuntimeVersion="2")
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_args.kwargs["qualifier"], "DEFAULT")

    def test_endpoint_update_or_missing_version_blocks(self):
        for endpoint in ({"status":"UPDATING","liveVersion":"2"},
                         {"status":"READY","liveVersion":"2","targetVersion":"3"},
                         {"status":"READY"}):
            self.runtime.control.get_agent_runtime_endpoint.return_value = endpoint
            with self.assertRaises(RuntimeError): self.runtime.analyze(self.target, self.summary)
        self.runtime.client.invoke_agent_runtime.assert_not_called()

    def test_unknown_multievent_stream_warns_not_normal(self):
        self.response('data: {"chunk":"{\\"findings\\":"}\n\ndata: {"chunk":"[]}"}\n', "text/event-stream")
        self.assertIsNone(self.runtime.analyze(self.target, self.summary)["fingerprint"])

    def test_json_string_and_result_envelopes(self):
        for body in (json.dumps(self.output), json.dumps({"result": self.output})):
            self.response(body)
            self.assertIsNotNone(self.runtime.analyze(self.target, self.summary)["fingerprint"])

    def test_fresh_client_per_analysis_closed_in_finally(self):
        self.response()
        self.runtime.analyze(self.target, self.summary)
        self.response()
        self.runtime.analyze(self.target, self.summary)
        calls = [c for c in self.runtime._boto3.client.call_args_list if c.args[0] == "bedrock-agentcore"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["config"], {"read_timeout": 900, "retries": {"total_max_attempts": 1}})
        self.assertEqual(self.runtime.client.close.call_count, 2)

    def test_client_closed_when_invoke_or_read_fails(self):
        self.runtime.client.invoke_agent_runtime.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError): self.runtime.analyze(self.target, self.summary)
        self.assertEqual(self.runtime.client.close.call_count, 1)
        self.runtime.client.invoke_agent_runtime.side_effect = None
        self.response("x" * 2_000_001)
        with self.assertRaises(RuntimeError): self.runtime.analyze(self.target, self.summary)
        self.assertEqual(self.runtime.client.close.call_count, 2)

    def test_client_creation_failure_is_predispatch(self):
        from trigger.runtime import PreDispatchError
        self.runtime._boto3.client.side_effect = RuntimeError("no client")
        with self.assertRaises(PreDispatchError): self.runtime.analyze(self.target, self.summary)

    def test_ensure_agentcore_lazy_control_standard_retry3(self):
        rt = Runtime.__new__(Runtime)
        rt._boto3 = MagicMock(); rt._Config = MagicMock(side_effect=lambda **kw: kw)
        rt._agentcore_ready = False; rt.harness = self.runtime.harness; rt.ac = self.runtime.ac
        rt._boto3.client.return_value.get_agent_runtime_endpoint.return_value = {"status": "READY", "liveVersion": "2"}
        rt._boto3.client.return_value.get_agent_runtime.return_value = {"environmentVariables": {"OPERATION_MODE": "report_only"}}
        rt.ensure_agentcore(); rt.ensure_agentcore()
        names = [c.args[0] for c in rt._boto3.client.call_args_list]
        self.assertEqual(names, ["bedrock-agentcore-control"])
        self.assertEqual(rt._boto3.client.call_args.kwargs["config"],
                         {"retries": {"total_max_attempts": 3, "mode": "standard"}})

    def test_single_json_fence_retains_output_and_structured_findings(self):
        expected = parse_findings(self.output)
        for header in ("```json", "```"):
            with self.subTest(header=header):
                output = header + "\n" + self.output + "\n```"
                self.response(output)
                result = self.runtime.analyze(self.target, self.summary)
                self.assertEqual(result["output"], output)
                self.assertEqual(result["findings"], expected)
                self.assertIsNotNone(result["fingerprint"])

    def test_http_failure_is_not_report(self):
        stream = self.response()
        self.runtime.client.invoke_agent_runtime.return_value["statusCode"] = 500
        with self.assertRaises(RuntimeError): self.runtime.analyze(self.target, self.summary)
        self.assertTrue(stream.closed)

    def test_oversized_response_is_bounded_and_closed(self):
        stream = self.response("x" * 2_000_001)
        with self.assertRaises(RuntimeError): self.runtime.analyze(self.target, self.summary)
        self.assertTrue(stream.closed)

    def test_empty_response_is_uncertain_failure(self):
        stream = self.response("")
        with self.assertRaises(RuntimeError): self.runtime.analyze(self.target, self.summary)
        self.assertTrue(stream.closed)

    def test_invalid_findings_retained_not_treated_healthy(self):
        self.response("plain report")
        result = self.runtime.analyze(self.target, self.summary)
        self.assertEqual(result["output"], "plain report")
        self.assertIsNone(result["findings"])
        self.assertIsNone(result["fingerprint"])

    def test_cross_review_only_when_explicitly_enabled(self):
        self.runtime.ac.should_cross_review.return_value = True
        self.runtime.ac.target_context_text.return_value = "db"
        self.runtime.ac.cross_review.return_value = {"status":"disagreement", "requires_human":True}
        self.response()
        result = self.runtime.analyze(self.target, self.summary)
        self.runtime.ac.cross_review.assert_called_once()
        self.assertEqual(result["mode"], "report_only")
        self.assertTrue(result["automation_blocked"])
        self.runtime.ac.cross_review_blocks_automation.assert_called_once_with(result["cross_review"])
        self.assertTrue(result["cross_review"]["requires_human"])

    def test_utf8_sns_payload_limit(self):
        self.runtime.notify({"kind":"analysis_changed", "server_id":"db", "output":"가"*90000, "job_id":"a"*64})
        message = self.runtime.sns.publish.call_args.kwargs["Message"]
        self.assertLess(len(message.encode()),240000)
        self.assertIn("retained",message)

    def test_finding_order_ignored(self):
        a={"issue_key":"a","severity":"warning","recommendation":"one"}
        b={"issue_key":"b","severity":"critical","recommendation":"two"}
        self.assertEqual(parse_findings(json.dumps({"findings":[a,b]})),parse_findings(json.dumps({"findings":[b,a]})))



class LazyAgentCoreInitTests(unittest.TestCase):
    """[N-01] 지연 초기화 회귀: 알림(MAX) 경로가 AgentCore 기동과 분리됐는지 검증."""

    def _env(self):
        return {"AWS_REGION": "us-east-1", "REPORT_TOPIC_ARN": "arn:aws:sns:us-east-1:111111111111:report"}

    def test_init_builds_sns_without_agentcore(self):
        # __init__ 은 SNS 만 만들고 AgentCore 자원·harness import·HARNESS_ID 검사는 하지 않는다.
        import importlib
        from unittest import mock
        made = {"clients": []}
        def fake_client(name, **kw):
            made["clients"].append(name)
            return MagicMock()
        with mock.patch.dict(os.environ, self._env(), clear=False), \
             mock.patch("boto3.client", side_effect=fake_client):
            rt = Runtime()
        # SNS 만 생성, bedrock-agentcore* 는 미생성
        self.assertIn("sns", made["clients"])
        self.assertNotIn("bedrock-agentcore", made["clients"])
        self.assertNotIn("bedrock-agentcore-control", made["clients"])
        # harness/control/client 는 아직 None, ready=False
        self.assertIsNone(rt.harness)
        self.assertIsNone(rt.control)
        self.assertFalse(hasattr(rt, "client"))  # [S-09] 분석마다 생성
        self.assertFalse(rt._agentcore_ready)
        self.assertTrue(hasattr(rt, "sns"))

    def test_init_succeeds_without_harness_id(self):
        # HARNESS_ID 미설정이어도 __init__ 은 성공해야 한다(알림 경로 보존). 검증은 analyze 시점.
        from unittest import mock
        env = self._env()
        env.pop("HARNESS_ID", None)
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("boto3.client", return_value=MagicMock()):
            rt = Runtime()  # 예외 없이 생성
        self.assertFalse(rt._agentcore_ready)

    def test_notify_does_not_require_agentcore(self):
        # notify 는 ensure_agentcore 를 호출하지 않고 SNS 만 사용한다.
        from unittest import mock
        with mock.patch.dict(os.environ, self._env(), clear=False), \
             mock.patch("boto3.client", return_value=MagicMock()):
            rt = Runtime()
        rt.ensure_agentcore = MagicMock(side_effect=AssertionError("notify must not init AgentCore"))
        rt.notify({"kind": "max", "server_id": "db", "metric": "cpu", "value": 99, "max": 90})
        rt.sns.publish.assert_called_once()

    def test_analyze_triggers_ensure_agentcore(self):
        # analyze 는 ensure_agentcore 를 통해 지연 초기화한다.
        from unittest import mock
        with mock.patch.dict(os.environ, self._env(), clear=False), \
             mock.patch("boto3.client", return_value=MagicMock()):
            rt = Runtime()
        called = {"n": 0}
        def fake_ensure():
            called["n"] += 1
            raise RuntimeError("stop after ensure")  # 이후 경로는 본 테스트 범위 밖
        rt.ensure_agentcore = fake_ensure
        with self.assertRaises(RuntimeError):
            rt.analyze({"server_id": "s", "db_identifier": "db"}, {"job_id": "a" * 64, "raw_ref": {"start": 1, "end": 2}})
        self.assertEqual(called["n"], 1)


class JsonFenceTests(unittest.TestCase):
    """[S-04] 단일 완전 json 코드 펜스 1개만 허용. 중첩/다른 언어/여러 펜스 거부, 스키마 완화 없음."""

    def setUp(self):
        self.finding = {"issue_key": "cpu", "severity": "warning", "recommendation": "inspect"}
        self.output = json.dumps({"findings": [self.finding]})

    def test_one_complete_json_or_bare_fence(self):
        for header in ("```json", "```"):
            for newline in ("\n", "\r\n"):
                with self.subTest(header=header, newline=newline):
                    output = " \t" + header + newline + self.output + newline + "```\n "
                    self.assertEqual(parse_findings(output), [self.finding])
                    self.assertEqual(parse_findings(header + newline + '{"findings":[]}' + newline + "```"), [])

    def test_plain_json_with_fence_text_inside_is_not_markdown(self):
        self.finding["recommendation"] = "inspect ```json example"
        self.assertEqual(parse_findings(json.dumps({"findings": [self.finding]})), [self.finding])

    def test_text_outside_or_multiple_blocks_are_rejected(self):
        block = "```json\n" + self.output + "\n```"
        for output in ("analysis\n" + block, block + "\nanalysis", block + "\n" + block):
            with self.subTest(output=output):
                self.assertIsNone(parse_findings(output))

    def test_nested_incomplete_or_other_fences_are_rejected(self):
        block = "```json\n" + self.output + "\n```"
        self.finding["recommendation"] = "inspect ```json example"
        nested_json = json.dumps({"findings": [self.finding]})
        for output in ("```json\n" + block + "\n```", "```json\n" + nested_json + "\n```",
                       "```json\n" + self.output, self.output + "\n```",
                       "```json\n" + self.output + "\n``", "```json " + self.output + "\n```",
                       "```python\n" + self.output + "\n```", "```JSON\n" + self.output + "\n```",
                       "````json\n" + self.output + "\n````", "```json\nnot json\n```", "```json\n```"):
            with self.subTest(output=output):
                self.assertIsNone(parse_findings(output))

    def test_fence_does_not_relax_finding_schema(self):
        invalid = ({}, [], None, {"findings": {}}, {"findings": [None]},
                   {"findings": [{**self.finding, "severity": "healthy"}]},
                   {"findings": [{**self.finding, "recommendation": " "}]},
                   {"findings": [{**self.finding, "issue_key": 1}]},
                   {"findings": [{"issue_key": "cpu", "severity": "warning"}]})
        for doc in invalid:
            for header in ("```json", "```"):
                with self.subTest(doc=doc, header=header):
                    self.assertIsNone(parse_findings(header + "\n" + json.dumps(doc) + "\n```"))


if __name__ == "__main__":unittest.main()
