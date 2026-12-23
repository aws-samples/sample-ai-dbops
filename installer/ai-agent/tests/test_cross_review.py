"""교차 판별(cross_review) 계약 검증 — Bedrock/네트워크 호출 없이 모든 모델 응답을 가짜로 주입한다.

검증 축: 설정 검증(범위·불린·엔드포인트) / 스키마 의미 검증 / 거짓 합의 차단 /
실패·타임아웃 fail-closed / 원본 결과 보존 / 리포트 상태 매핑 / 원격 모델 선언 대조.
"""
import json
import os
import sys
import unittest
from pathlib import Path
import unittest.mock
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda"))
import aiops_common as ac  # noqa: E402

CROSS_REVIEW_ENV = ("CROSS_REVIEW_ENABLED", "CROSS_REVIEW_MAX_ROUNDS", "CROSS_REVIEW_MAX_TOKENS",
                    "CROSS_REVIEW_GRADES", "CROSS_REVIEW_MODEL_ID", "DEBATE_MODEL_ID",
                    "PRIMARY_MODEL_ID", ac._ENDPOINT_ALLOWLIST_ENV) + ac._ENDPOINT_ENV_KEYS


def review(verdict="agree", needs_action=False, problem="커넥션 포화", action="조치 불필요",
           rationale="근거", **extra):
    payload = {"verdict": verdict, "needs_action": needs_action, "problem": problem,
               "recommended_action": action, "rationale": rationale, "risk": "낮음"}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def findings_output(severity="warning", recommendation="max_connections 를 500 으로 상향",
                    issue_key="connections_saturation", summary="커넥션 포화"):
    return json.dumps({"findings": [{"issue_key": issue_key, "severity": severity,
                                     "recommendation": recommendation}],
                       "summary": summary}, ensure_ascii=False)


class CleanEnv(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in CROSS_REVIEW_ENV}
        for k in CROSS_REVIEW_ENV:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class ConfigTests(CleanEnv):
    def test_default_is_disabled_and_models_independently_parameterized(self):
        cfg = ac.load_model_config()
        self.assertFalse(cfg["cross_review_enabled"])
        self.assertFalse(ac.should_cross_review(cfg, "gold"))
        os.environ.update({"PRIMARY_MODEL_ID": "anthropic.claude-x-1:0",
                           "DEBATE_MODEL_ID": "anthropic.claude-y-1:0",
                           "CROSS_REVIEW_MODEL_ID": "openai.gpt-oss-120b-1:0"})
        cfg = ac.load_model_config()
        self.assertEqual((cfg["primary_model_id"], cfg["debate_model_id"], cfg["review_model_id"]),
                         ("anthropic.claude-x-1:0", "anthropic.claude-y-1:0", "openai.gpt-oss-120b-1:0"))

    def test_debate_model_defaults_to_primary_only_when_unset(self):
        os.environ["PRIMARY_MODEL_ID"] = "anthropic.claude-x-1:0"
        self.assertEqual(ac.load_model_config()["debate_model_id"], "anthropic.claude-x-1:0")

    def test_enabled_requires_explicit_opt_in(self):
        os.environ["CROSS_REVIEW_ENABLED"] = "true"
        cfg = ac.load_model_config()
        self.assertTrue(ac.should_cross_review(cfg, "gold"))
        self.assertFalse(ac.should_cross_review(cfg, "platinum"))

    def test_junk_boolean_is_rejected_not_quietly_truthy_or_falsy(self):
        for junk in ("ture", "enabled", "2", "y", "off ?"):
            os.environ["CROSS_REVIEW_ENABLED"] = junk
            with self.assertRaises(ValueError):
                ac.load_model_config()

    def test_max_rounds_validated_1_to_3_without_silent_clamp(self):
        for value in ("1", "2", "3"):
            os.environ["CROSS_REVIEW_MAX_ROUNDS"] = value
            self.assertEqual(ac.load_model_config()["max_rounds"], int(value))
        for bad in ("0", "4", "5", "-1", "3.5", "three", ""):
            os.environ["CROSS_REVIEW_MAX_ROUNDS"] = bad
            if bad == "":
                self.assertEqual(ac.load_model_config()["max_rounds"], 3)
                continue
            with self.assertRaises(ValueError):
                ac.load_model_config()

    def test_max_tokens_range_matches_published_bounds(self):
        self.assertEqual(ac.MAX_TOKENS_RANGE, (256, 8192))
        for value in ("256", "2000", "8192"):
            os.environ["CROSS_REVIEW_MAX_TOKENS"] = value
            self.assertEqual(ac.load_model_config()["max_tokens"], int(value))
        for bad in ("255", "8193", "0", "-1", "2k"):
            os.environ["CROSS_REVIEW_MAX_TOKENS"] = bad
            with self.assertRaises(ValueError):
                ac.load_model_config()

    def test_grades_must_be_lowercase_tokens(self):
        os.environ["CROSS_REVIEW_GRADES"] = "gold,SILVER"
        with self.assertRaises(ValueError):
            ac.load_model_config()
        os.environ["CROSS_REVIEW_GRADES"] = " , "
        with self.assertRaises(ValueError):
            ac.load_model_config()

    def test_external_model_ids_rejected(self):
        for bad in ("gpt-4o", "https://api.openai.com/v1", "sk-abcdef", ""):
            with self.assertRaises(ValueError):
                ac.validate_bedrock_model_id(bad, "review")

    def test_official_bedrock_runtime_endpoints_accepted(self):
        for url in ("https://bedrock-runtime.ap-northeast-2.amazonaws.com",
                    "https://bedrock-runtime.ap-northeast-2.amazonaws.com/",
                    "https://bedrock-runtime-fips.us-gov-west-1.amazonaws.com",
                    "https://bedrock-runtime.cn-north-1.amazonaws.com.cn",
                    "https://bedrock-runtime.ap-northeast-2.amazonaws.com:443"):
            for key in ac._ENDPOINT_ENV_KEYS:
                os.environ[key] = url
                self.assertEqual(ac.load_model_config()["max_rounds"], 3, url)
                os.environ.pop(key)

    def test_rejected_endpoint_forms_block_startup(self):
        rejected = [
            "https://api.openai.com/v1",                                  # 외부 LLM API
            "http://bedrock-runtime.ap-northeast-2.amazonaws.com",         # 평문
            "https://s3.ap-northeast-2.amazonaws.com",                     # 다른 AWS 서비스
            "https://bedrock-agentcore.ap-northeast-2.amazonaws.com",      # 다른 Bedrock 서비스
            "https://bedrock-runtime.ap-northeast-2.amazonaws.com.evil.io",
            "https://user:secret@bedrock-runtime.ap-northeast-2.amazonaws.com",
            "https://bedrock-runtime.ap-northeast-2.amazonaws.com?key=sk-abc",
            "https://bedrock-runtime.ap-northeast-2.amazonaws.com#f",
            "https://bedrock-runtime.ap-northeast-2.amazonaws.com/v1/proxy",
            "https://bedrock-runtime.ap-northeast-2.amazonaws.com:8443",
            "https://vpce-0abc-xyz.bedrock-runtime.ap-northeast-2.vpce.amazonaws.com",  # 미등록 VPCE
        ]
        for url in rejected:
            for key in ac._ENDPOINT_ENV_KEYS:
                os.environ[key] = url
                with self.assertRaises(ValueError, msg=url):
                    ac.load_model_config()
                os.environ.pop(key)

    def test_vpc_endpoint_allowed_only_when_explicitly_listed(self):
        host = "vpce-0abc-xyz.bedrock-runtime.ap-northeast-2.vpce.amazonaws.com"
        os.environ["AWS_ENDPOINT_URL_BEDROCK_RUNTIME"] = f"https://{host}"
        with self.assertRaises(ValueError):
            ac.load_model_config()
        os.environ[ac._ENDPOINT_ALLOWLIST_ENV] = f"other.example, {host}"
        self.assertTrue(ac.load_model_config())

    def test_endpoint_error_never_echoes_full_url_or_credentials(self):
        os.environ["AWS_ENDPOINT_URL_BEDROCK_RUNTIME"] = \
            "https://user:sk-supersecret@proxy.example.com/v1?token=abc"
        with self.assertRaises(ValueError) as ctx:
            ac.load_model_config()
        message = str(ctx.exception)
        self.assertNotIn("sk-supersecret", message)
        self.assertNotIn("token=abc", message)
        self.assertNotIn("/v1", message)
        self.assertIn("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", message)

    def test_effective_client_endpoint_is_validated_before_converse(self):
        client = MagicMock()
        client.meta.endpoint_url = "https://proxy.example.com"   # 공유 config 로 주입된 경우
        with patch.object(ac.boto3, "client", return_value=client):
            with self.assertRaises(ValueError):
                ac._bedrock_runtime()
        client.converse.assert_not_called()

    def test_sdk_internal_retries_are_disabled(self):
        client = MagicMock()
        client.meta.endpoint_url = "https://bedrock-runtime.ap-northeast-2.amazonaws.com"
        with patch.object(ac.boto3, "client", return_value=client) as factory:
            ac._bedrock_runtime()
        config = factory.call_args.kwargs["config"]
        self.assertEqual(config.retries, {"total_max_attempts": 1})
        self.assertEqual(config.read_timeout, ac._CONVERSE_READ_TIMEOUT)


class SchemaTests(unittest.TestCase):
    def test_valid_payload_accepted(self):
        self.assertEqual(ac.validate_review_payload(json.loads(review())), "")

    def test_semantic_violations_rejected(self):
        base = json.loads(review())
        cases = [
            {**base, "verdict": "mostly agree"},
            {**base, "verdict": None},
            {**base, "needs_action": "true"},
            {**base, "needs_action": 1},
            {**base, "problem": "   "},
            {**base, "recommended_action": ""},
            {**base, "rationale": None},
            {**base, "risk": {"level": "high"}},
            {k: v for k, v in base.items() if k != "verdict"},
            [base],
            "agree",
        ]
        for case in cases:
            self.assertNotEqual(ac.validate_review_payload(case), "", f"accepted: {case!r}")

    def test_malformed_text_raises_instead_of_fabricating_a_verdict(self):
        for text in ("", "   ", "모델이 답변을 거부했습니다", "{not json", '{"verdict":"agree"}'):
            with self.assertRaises(ac.ModelResponseError) as ctx:
                ac._parse_review(text)
            self.assertEqual(ctx.exception.kind, "schema_error")

    def test_parse_keeps_only_contract_fields(self):
        parsed = ac._parse_review("설명\n" + review(junk="<script>", risk="낮음") + "\n끝")
        self.assertNotIn("junk", parsed)
        self.assertEqual(parsed["risk"], "낮음")


class PrimaryPositionTests(unittest.TestCase):
    def test_structured_findings_recovered(self):
        pos = ac.extract_primary_position(findings_output())
        self.assertTrue(pos["needs_action"])
        self.assertEqual(pos["issue_keys"], ["connections_saturation"])

    def test_info_only_findings_need_no_action(self):
        self.assertFalse(ac.extract_primary_position(findings_output(severity="info"))["needs_action"])

    def test_contract_violations_are_unstructured(self):
        for bad in ("자유 서술 리포트", "{}", json.dumps({"findings": "none"}),
                    json.dumps({"findings": [{"issue_key": "k", "severity": "bad", "recommendation": "r"}]}),
                    json.dumps({"findings": [{"issue_key": "", "severity": "warning", "recommendation": "r"}]})):
            self.assertIsNone(ac.extract_primary_position(bad))


class AgreementTests(unittest.TestCase):
    """합의 판정은 근사 비교가 아니라 정규화 완전 일치여야 한다."""

    def test_identical_action_agrees_ignoring_case_and_spacing(self):
        self.assertTrue(ac._actions_agree("Max_Connections 를  500 으로 상향.",
                                          "max_connections 를 500 으로 상향"))

    def test_confirmed_no_action_phrasings_agree(self):
        for a in ("조치 불필요", "조치없음", "No Action Needed", "N/A"):
            self.assertTrue(ac._actions_agree(a, "조치 불필요"), a)

    def test_no_action_match_is_not_substring_based(self):
        self.assertFalse(ac._actions_agree("rename table na_users", "조치 불필요"))
        self.assertFalse(ac._actions_agree("none of the replicas are healthy; 페일오버", "none"))

    def test_numeric_difference_is_disagreement(self):
        self.assertFalse(ac._actions_agree("max_connections 를 200 으로 상향",
                                           "max_connections 를 20 으로 상향"))

    def test_direction_difference_is_disagreement(self):
        self.assertFalse(ac._actions_agree("increase max_connections to 200",
                                           "decrease max_connections to 200"))
        self.assertFalse(ac._actions_agree("max_connections 를 200 으로 상향",
                                           "max_connections 를 200 으로 하향"))

    def test_negation_difference_is_disagreement(self):
        self.assertFalse(ac._actions_agree("do not restart the server", "restart the server"))
        self.assertFalse(ac._actions_agree("인스턴스를 재시작하지 말 것", "인스턴스를 재시작"))

    def test_empty_action_never_agrees(self):
        self.assertFalse(ac._actions_agree("", ""))
        self.assertFalse(ac._actions_agree("   ", "max_connections 상향"))

    def test_divergence_flags_needs_action_action_and_problem(self):
        primary = {"needs_action": True, "problem": "커넥션 포화",
                   "recommended_action": "max_connections 를 500 으로 상향",
                   "issue_keys": ["connections_saturation"]}
        self.assertEqual(ac._divergence(primary, dict(primary)), [])
        self.assertEqual(ac._divergence(primary, {**primary, "needs_action": False}), ["needs_action"])
        diffs = ac._divergence(primary, {"needs_action": True, "problem": "디스크 포화",
                                         "recommended_action": "스토리지를 2TB 로 확장"})
        self.assertIn("recommended_action", diffs)
        self.assertIn("problem", diffs)

    def test_issue_key_match_respects_token_boundaries(self):
        primary = ac.extract_primary_position(findings_output(issue_key="cpu", summary=""))
        reviewer = {"needs_action": True, "problem": "not_cpu 문제로 판단",
                    "recommended_action": primary["recommended_action"]}
        self.assertIn("problem", ac._divergence(primary, reviewer))
        reviewer["problem"] = "cpu 포화"
        self.assertEqual(ac._divergence(primary, reviewer), [])

    def test_normalization_scope_is_case_whitespace_and_trailing_punctuation_only(self):
        self.assertEqual(ac._normalize("  Max_Connections  를  500 으로 상향. "),
                         "max_connections 를 500 으로 상향")
        self.assertNotEqual(ac._normalize("500 으로 상향"), ac._normalize("500으로 상향"))

    def test_different_issue_key_blocks_agreement(self):
        primary = ac.extract_primary_position(findings_output(issue_key="connections_saturation",
                                                              summary=""))
        reviewer = {"needs_action": True, "problem": "disk_full 로 인한 포화",
                    "recommended_action": primary["recommended_action"]}
        self.assertIn("problem", ac._divergence(primary, reviewer))
        reviewer["problem"] = "connections_saturation 확인됨"
        self.assertEqual(ac._divergence(primary, reviewer), [])

    def test_no_action_claim_with_concrete_action_is_divergent(self):
        primary = {"needs_action": False, "problem": "정상", "recommended_action": "조치 불필요"}
        reviewer = {"needs_action": False, "problem": "정상", "recommended_action": "max_connections 상향"}
        self.assertEqual(ac._divergence(primary, reviewer), ["recommended_action"])


class CrossReviewFlowTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"review_model_id": "openai.gpt-oss-120b-1:0",
                    "debate_model_id": "anthropic.claude-test-1:0",
                    "primary_model_id": "anthropic.claude-test-1:0",
                    "max_rounds": 3, "max_tokens": 2000}
        self.primary = findings_output()

    def run_review(self, responses, primary=None):
        with patch.object(ac, "_converse", side_effect=responses) as conv:
            result = ac.cross_review(self.cfg, "대상", "알람", primary or self.primary)
        return result, conv

    def test_initial_review_is_a_separate_round_and_consensus_stops_early(self):
        agree = review(verdict="agree", needs_action=True, problem="커넥션 포화",
                       action="max_connections 를 500 으로 상향")
        result, conv = self.run_review([agree])
        self.assertEqual(result["status"], "consensus")
        self.assertFalse(result["requires_human"])
        self.assertFalse(ac.cross_review_blocks_automation(result))
        self.assertEqual(conv.call_count, 1)
        self.assertEqual([r["round"] for r in result["rounds"]], [0])

    def test_agree_with_materially_different_action_is_not_consensus(self):
        # 검토자는 agree 라고 말하지만 조치 방향(상향 vs 하향)과 문제 식별이 1차 진단과 다르다.
        false_agree = review(verdict="agree", needs_action=True, problem="디스크 포화",
                             action="max_connections 를 50 으로 하향")
        primary_holds = review(verdict="disagree", needs_action=True, problem="커넥션 포화",
                               action="max_connections 를 500 으로 상향")
        result, conv = self.run_review([false_agree, primary_holds, false_agree,
                                        primary_holds, false_agree, primary_holds, false_agree])
        self.assertEqual(result["status"], "disagreement")
        self.assertTrue(result["requires_human"])
        self.assertTrue(ac.cross_review_blocks_automation(result))
        self.assertEqual(result["rounds"][0]["false_agreement_fields"], ["recommended_action", "problem"])
        self.assertEqual(result["divergence"], ["recommended_action", "problem"])
        self.assertEqual(conv.call_count, 7)  # 라운드 0 + (반박·재검토) x 3

    def test_agree_with_opposite_needs_action_is_not_consensus(self):
        reviewer_says_fine = review(verdict="agree", needs_action=False,
                                    problem="커넥션 포화", action="조치 불필요")
        primary_holds = review(verdict="disagree", needs_action=True, problem="커넥션 포화",
                               action="max_connections 를 500 으로 상향")
        result, _ = self.run_review([reviewer_says_fine, primary_holds, reviewer_says_fine,
                                     primary_holds, reviewer_says_fine, primary_holds,
                                     reviewer_says_fine])
        self.assertEqual(result["status"], "disagreement")
        self.assertIn("needs_action", result["rounds"][0]["false_agreement_fields"])

    def test_debate_resolves_on_round_one(self):
        disagree = review(verdict="disagree", needs_action=True, problem="커넥션 포화",
                          action="max_connections 를 500 으로 상향")
        accept = review(verdict="agree", needs_action=True, problem="커넥션 포화",
                        action="max_connections 를 500 으로 상향")
        result, conv = self.run_review([disagree, accept])
        self.assertEqual(result["status"], "consensus")
        self.assertEqual(conv.call_count, 2)
        self.assertEqual([(r["round"], r["speaker"]) for r in result["rounds"]],
                         [(0, "reviewer"), (1, "primary")])

    def test_round_budget_is_capped_by_max_rounds(self):
        self.cfg["max_rounds"] = 1
        result, conv = self.run_review([review(verdict="disagree", needs_action=True,
                                               problem="커넥션 포화", action="페일오버")] * 3)
        self.assertEqual(result["status"], "disagreement")
        self.assertEqual(conv.call_count, 3)

    def test_unstructured_primary_agreement_is_not_claimed_as_consensus(self):
        result, _ = self.run_review([review(verdict="agree", needs_action=True, action="페일오버")],
                                    primary="자유 서술 리포트: 커넥션이 포화 상태입니다.")
        self.assertEqual(result["status"], "consensus_unverified")
        self.assertTrue(result["requires_human"])
        self.assertTrue(ac.cross_review_blocks_automation(result))
        self.assertFalse(result["primary_structured"])

    def test_model_failure_is_incomplete_and_preserves_primary_output(self):
        with patch.object(ac, "_converse", side_effect=ac.ModelResponseError("timeout: read timed out", "timeout")):
            result = ac.cross_review(self.cfg, "대상", "알람", self.primary)
        self.assertEqual(result["status"], "incomplete")
        self.assertTrue(result["requires_human"])
        self.assertIsNone(result["final"])
        self.assertIn("reviewer_initial", result["reason"])
        self.assertEqual(result["primary_output_preserved"], self.primary)
        self.assertTrue(ac.cross_review_blocks_automation(result))

    def test_malformed_reviewer_answer_is_incomplete_not_agreement(self):
        result, _ = self.run_review(["모델이 JSON 대신 산문을 반환했습니다"])
        self.assertEqual(result["status"], "incomplete")
        self.assertIn("schema_error", result["reason"])

    def test_failure_mid_debate_keeps_rounds_and_fails_closed(self):
        disagree = review(verdict="disagree", needs_action=True, action="페일오버")
        result, _ = self.run_review([disagree, ac.ModelResponseError("timeout", "timeout")])
        self.assertEqual(result["status"], "incomplete")
        self.assertIn("debate_round_1", result["reason"])
        self.assertEqual(len(result["rounds"]), 1)

    def test_empty_converse_text_is_a_model_error(self):
        client = MagicMock()
        client.converse.return_value = {"output": {"message": {"content": [{"text": "   "}]}}}
        with patch.object(ac, "_bedrock_runtime", return_value=client):
            with self.assertRaises(ac.ModelResponseError) as ctx:
                ac._converse("openai.gpt-oss-120b-1:0", "s", "u", 2000)
        self.assertEqual(ctx.exception.kind, "empty_response")

    def test_converse_failure_is_classified_and_redacted(self):
        client = MagicMock()
        client.converse.side_effect = RuntimeError(
            "AccessDeniedException: user arn:aws:iam::123456789012:role/aiops not authorized from 10.1.2.3")
        with patch.object(ac, "_bedrock_runtime", return_value=client):
            with self.assertRaises(ac.ModelResponseError) as ctx:
                ac._converse("openai.gpt-oss-120b-1:0", "s", "u", 2000)
        message = str(ctx.exception)
        self.assertTrue(message.startswith("access_denied:"))
        self.assertNotIn("123456789012", message)
        self.assertNotIn("10.1.2.3", message)

    def test_cross_review_failure_envelope_redacts_and_blocks(self):
        envelope = ac.cross_review_failure(
            RuntimeError("ReadTimeoutError on arn:aws:bedrock:ap-northeast-2:123456789012:foundation-model/x"),
            primary_output=self.primary)
        self.assertEqual(envelope["status"], "incomplete")
        self.assertTrue(envelope["requires_human"])
        self.assertTrue(envelope["reason"].startswith("timeout:"))
        self.assertNotIn("123456789012", envelope["reason"])
        self.assertEqual(envelope["primary_output_preserved"], self.primary)

    def test_automation_gate_fails_closed_on_unknown_shapes(self):
        self.assertTrue(ac.cross_review_blocks_automation({"status": "error", "requires_human": True}))
        # 교차 판별 미적용(None)만 통과. 빈/불완전/형식오류 결과는 상태 불명이므로 차단.
        self.assertFalse(ac.cross_review_blocks_automation(None))
        for unknown in ({}, {"status": "consensus"}, {"status": "consensus", "requires_human": None},
                        {"status": "consensus", "requires_human": 0},
                        {"requires_human": False}, "consensus", [], 0):
            self.assertTrue(ac.cross_review_blocks_automation(unknown), repr(unknown))
        self.assertFalse(ac.cross_review_blocks_automation({"status": "consensus", "requires_human": False}))

    def test_report_text_exposes_both_sides_when_unresolved(self):
        result, _ = self.run_review([review(verdict="disagree", needs_action=True, problem="디스크 포화",
                                            action="스토리지 확장")] * 7)
        text = ac.cross_review_text(result)
        self.assertIn("의견 불일치", text)
        self.assertIn("1차 진단(Claude)", text)
        self.assertIn("검토 모델", text)

    def test_report_text_for_incomplete_marks_not_consensus(self):
        text = ac.cross_review_text(ac.cross_review_failure("timeout: read timed out"))
        self.assertIn("미완", text)
        self.assertIn("자동 실행 근거로 사용 금지", text)


class ModelBindingTests(unittest.TestCase):
    def test_declared_match_never_claims_actual_inference_proof(self):
        res = ac.verify_primary_model_configuration(
            "anthropic.claude-x-1:0", {"PRIMARY_MODEL_ID": "anthropic.claude-x-1:0"})
        self.assertEqual(res["status"], "declared_match")
        self.assertEqual(res["evidence_level"], "environment_declaration")
        self.assertFalse(res["actual_selection_verified"])

    def test_declared_mismatch_reported_for_fail_closed_dispatch(self):
        res = ac.verify_primary_model_configuration(
            "anthropic.claude-x-1:0", {"PRIMARY_MODEL_ID": "anthropic.claude-y-1:0"})
        self.assertEqual(res["status"], "declared_mismatch")
        self.assertIn("anthropic.claude-y-1:0", res["message"])

    def test_undeclared_is_flagged_not_assumed_equal(self):
        for env in (None, {}, {"OPERATION_MODE": "report_only"}, {"PRIMARY_MODEL_ID": "  "}, "env"):
            res = ac.verify_primary_model_configuration("anthropic.claude-x-1:0", env)
            self.assertEqual(res["status"], "undeclared")
            self.assertIsNone(res["declared"])
        self.assertIn("원격 미선언", ac.primary_model_label("anthropic.claude-x-1:0", res))


class ParentIntegrationContractTests(unittest.TestCase):
    """부모 소유 파일(trigger/runtime.py · invoke_harness.py)이 호출하는 공개 API 를 고정한다.

    MagicMock 으로 대체된 단위 테스트는 '메서드가 없어진 것'을 잡지 못하므로, 실제 모듈 객체에서
    이름·시그니처·실패 의미를 직접 확인한다.
    """

    PUBLIC_API = ("load_model_config", "should_cross_review", "cross_review", "cross_review_text",
                  "cross_review_failure", "cross_review_blocks_automation",
                  "verify_primary_model_configuration", "primary_model_label",
                  "validate_bedrock_model_id", "validate_bedrock_endpoint",
                  "assert_bedrock_endpoint_url", "validate_review_payload",
                  "extract_primary_position", "publish_report")

    def test_public_api_names_exist_and_are_callable(self):
        for name in self.PUBLIC_API:
            self.assertTrue(callable(getattr(ac, name, None)), f"missing API: {name}")

    def test_runtime_shaped_detail_fails_closed_on_mismatch(self):
        # trigger/runtime.py: detail = control.get_agent_runtime(...) 의 실제 형태로 호출한다.
        detail = {"environmentVariables": {"OPERATION_MODE": "report_only",
                                           "PRIMARY_MODEL_ID": "anthropic.claude-other-1:0"}}
        result = ac.verify_primary_model_configuration("anthropic.claude-sonnet-4-5-20250929-v1:0",
                                                       detail.get("environmentVariables"))
        self.assertEqual(result["status"], "declared_mismatch")
        self.assertTrue(result["message"])
        self.assertFalse(result["actual_selection_verified"])
        self.assertEqual(result["declaration_env"], ac.PRIMARY_MODEL_DECLARATION_ENV)

    def test_runtime_shaped_detail_declared_match(self):
        model = "anthropic.claude-sonnet-4-5-20250929-v1:0"
        detail = {"environmentVariables": {"OPERATION_MODE": "report_only", "PRIMARY_MODEL_ID": model}}
        result = ac.verify_primary_model_configuration(model, detail.get("environmentVariables"))
        self.assertEqual(result["status"], "declared_match")
        self.assertFalse(result["actual_selection_verified"])

    def test_invoke_harness_failure_fallback_shape(self):
        envelope = ac.cross_review_failure("boom")
        for key in ("status", "requires_human", "rounds", "final", "reason", "primary_output_preserved"):
            self.assertIn(key, envelope)
        self.assertEqual(envelope["status"], "incomplete")
        self.assertTrue(ac.cross_review_blocks_automation(envelope))


class GuardFailClosedTests(CleanEnv):
    """security/action_guard._cross_review_forces_human — 설정 불명은 자동 실행 금지."""

    def setUp(self):
        super().setUp()
        import importlib.util
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("_guard_under_test",
                                                      root / "security" / "action_guard.py")
        self.guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.guard)

    def test_valid_enabled_applies_grade_filter(self):
        os.environ["CROSS_REVIEW_ENABLED"] = "true"
        os.environ["CROSS_REVIEW_GRADES"] = "gold"
        self.assertTrue(self.guard._cross_review_forces_human("gold"))
        self.assertFalse(self.guard._cross_review_forces_human("bronze"))

    def test_valid_disabled_does_not_force_approval(self):
        for token in ("false", "0", "no", "off", "FALSE"):
            os.environ["CROSS_REVIEW_ENABLED"] = token
            self.assertFalse(self.guard._cross_review_forces_human("gold"), token)

    def test_garbage_enabled_forces_approval_instead_of_silent_false(self):
        for junk in ("ture", "enabled", "2", "y", "maybe", "-"):
            os.environ["CROSS_REVIEW_ENABLED"] = junk
            self.assertTrue(self.guard._cross_review_forces_human("gold"), junk)

    def test_malformed_or_empty_grade_list_forces_approval(self):
        os.environ["CROSS_REVIEW_ENABLED"] = "true"
        for junk in (" , ", "", "GOLD", "gold,SILVER", "gold-1", "gold 1"):
            os.environ["CROSS_REVIEW_GRADES"] = junk
            self.assertTrue(self.guard._cross_review_forces_human("bronze"), repr(junk))
        # 빈 항목만 있는 구분자는 로더와 동일하게 무시한다 (불명 아님).
        os.environ["CROSS_REVIEW_GRADES"] = "gold,,"
        self.assertFalse(self.guard._cross_review_forces_human("bronze"))
        self.assertTrue(self.guard._cross_review_forces_human("gold"))

    def test_blank_env_falls_through_to_yaml_not_silently_false(self):
        os.environ["CROSS_REVIEW_ENABLED"] = "   "
        # 저장소 기본 yaml 은 enabled:false 이므로 강제하지 않는다 (명시적 꺼짐).
        self.assertFalse(self.guard._cross_review_forces_human("gold"))

    def test_yaml_unparseable_enabled_value_forces_approval(self):
        with patch.object(self.guard.os.path, "exists", return_value=True), \
             patch("builtins.open", unittest.mock.mock_open(
                 read_data="cross_review:\n  enabled: maybe\n  apply_to_grades: [gold]\n")):
            self.assertTrue(self.guard._cross_review_forces_human("gold"))

    def test_yaml_explicit_false_does_not_force_approval(self):
        with patch.object(self.guard.os.path, "exists", return_value=True), \
             patch("builtins.open", unittest.mock.mock_open(
                 read_data="cross_review:\n  enabled: false\n  apply_to_grades: [gold]\n")):
            self.assertFalse(self.guard._cross_review_forces_human("gold"))

    def test_yaml_string_false_is_treated_as_false_not_truthy(self):
        with patch.object(self.guard.os.path, "exists", return_value=True), \
             patch("builtins.open", unittest.mock.mock_open(
                 read_data="cross_review:\n  enabled: \"false\"\n  apply_to_grades: [gold]\n")):
            self.assertFalse(self.guard._cross_review_forces_human("gold"))

    def test_yaml_enabled_with_bad_grade_list_forces_approval(self):
        for grades in ("apply_to_grades: \"gold,SILVER\"", "apply_to_grades: []",
                       "apply_to_grades: 5"):
            with patch.object(self.guard.os.path, "exists", return_value=True), \
                 patch("builtins.open", unittest.mock.mock_open(
                     read_data=f"cross_review:\n  enabled: true\n  {grades}\n")):
                self.assertTrue(self.guard._cross_review_forces_human("gold"), grades)

    def test_guard_token_sets_match_the_loader(self):
        self.assertEqual(set(self.guard._CR_TRUE_TOKENS), set(ac._TRUE_TOKENS))
        self.assertEqual(set(self.guard._CR_FALSE_TOKENS), set(ac._FALSE_TOKENS))


class PublishReportStatusTests(unittest.TestCase):
    def setUp(self):
        self.ctx = {"identifier": "prod-db", "tags": {}, "region": "ap-northeast-2", "service": "rds"}
        self.env = patch.dict(os.environ, {"REPORT_TOPIC_ARN": "", "REPORT_TABLE": ""}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def publish(self, cr, executed=False, mode="auto_execute", extra=None):
        with patch.object(ac, "boto3") as b:
            out = ac.publish_report(self.ctx, "알람 대응", mode, "gold", "알람", "1차 진단 본문",
                                    cr, executed=executed, extra=extra)
            b.client.assert_not_called()
        return out

    def test_every_unverified_outcome_requires_approval(self):
        expected = {"disagreement": "의견불일치-승인필요",
                    "consensus_unverified": "합의검증불가-승인필요",
                    "incomplete": "교차판별미완-승인필요",
                    "error": "교차판별미완-승인필요"}
        for status, label in expected.items():
            out = self.publish({"status": status, "requires_human": True, "rounds": []})
            self.assertEqual(out["status"], label)

    def test_verified_consensus_allows_normal_status(self):
        out = self.publish({"status": "consensus", "requires_human": False, "rounds": [],
                            "final": json.loads(review())}, executed=True)
        self.assertEqual(out["status"], "조치수행")

    def test_execution_without_verified_consensus_is_flagged(self):
        out = self.publish({"status": "incomplete", "requires_human": True, "rounds": []}, executed=True)
        self.assertIn("정책 위반", out["status"])

    def test_no_cross_review_keeps_prior_behavior(self):
        self.assertEqual(self.publish(None, mode="report_only")["status"], "권고(조치 미수행)")

    def test_model_label_limitation_is_not_hidden(self):
        verification = ac.verify_primary_model_configuration("anthropic.claude-x-1:0", {})
        out = self.publish(None, extra={"primary_model_verification": verification})
        self.assertTrue(out["report_id"].startswith("rpt-"))


if __name__ == "__main__":
    unittest.main()
