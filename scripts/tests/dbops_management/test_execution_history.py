"""실행 이력(저널/승인) 연결 설정 — 설정 검증 · 토큰 · 최소권한 IAM.

콘솔은 --execution-region 과 --approval-table 이 함께 있을 때만 실행 이력을 읽는다.
한쪽만 설정된 상태를 허용하면 UI 가 '승인 요청 0건' 을 보여주고 운영자는 '승인 없음' 으로
오독한다 → 설정 단계에서 막는다.
"""
import json
import unittest

import support

from dbops_management import provision, render
from dbops_management.config import DEFAULT_JOURNAL_LOG_GROUP, load
from dbops_management.errors import DeployError

#: ai-agent/setup/deploy-trigger.sh 의 HARNESS_ID 검증식을 통과하는 Runtime ARN.
RUNTIME_ARN = "arn:aws:bedrock-agentcore:ap-northeast-2:111122223333:runtime/dbops-harness"

BLOCK = {
    "aws_region": "ap-northeast-2",
    "console_execution_region": "ap-northeast-2",
    "aiops_approval_table": "aiops-approval-requests",
    "aiops_execution_journal_log_group": "/aiops/action-executions",
}


class Schema(unittest.TestCase):
    def test_absent_block_means_history_unconfigured(self):
        config = support.config()
        self.assertFalse(config.execution_history_enabled)
        self.assertEqual(config.automatic_analysis, {})

    def test_unknown_keys_refused(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(automatic_analysis=dict(BLOCK, approval_tabel="typo")))
        self.assertEqual(caught.exception.code, "automatic_analysis_unknown_keys")

    def test_region_and_table_must_come_together(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(automatic_analysis={"console_execution_region": "ap-northeast-2"}))
        self.assertEqual(caught.exception.code, "approval_table_required")
        with self.assertRaises(DeployError) as caught:
            load(support.document(automatic_analysis={"aiops_approval_table": "t-approvals"}))
        self.assertEqual(caught.exception.code, "execution_region_required")

    def test_value_formats_validated(self):
        cases = [
            ({"console_execution_region": "seoul", "aiops_approval_table": "t-approvals"}, "invalid_execution_region"),
            ({"console_execution_region": "ap-northeast-2", "aiops_approval_table": "x"}, "invalid_approval_table"),
            ({"console_execution_region": "ap-northeast-2", "aiops_approval_table": "t-approvals",
              "aiops_execution_journal_log_group": "aiops/no-leading-slash"}, "invalid_journal_log_group"),
            ({"console_execution_region": "ap-northeast-2", "aiops_approval_table": "t-approvals",
              "trigger_remote_readonly_ack": "yes"}, "invalid_readonly_ack"),
            ({"console_execution_region": "ap-northeast-2", "aiops_approval_table": "t-approvals",
              "trigger_remote_readonly_ack": True}, "invalid_automatic_analysis_value"),
            ({"console_execution_region": "ap-northeast-2", "aiops_approval_table": "t-approvals",
              "trigger_remote_readonly_ack": "   "}, "invalid_readonly_ack"),
            ({"console_execution_region": "ap-northeast-2", "aiops_approval_table": "t-approvals",
              "harness_id": "dbops-harness"}, "invalid_harness_id"),
            ({"console_execution_region": "ap-northeast-2", "aiops_approval_table": "t-approvals",
              "harness_id": RUNTIME_ARN,
              "trigger_remote_readonly_ack": RUNTIME_ARN.replace("dbops-harness", "other")},
             "readonly_ack_mismatch"),
        ]
        for block, code in cases:
            with self.subTest(block=block):
                with self.assertRaises(DeployError) as caught:
                    load(support.document(automatic_analysis=block))
                self.assertEqual(caught.exception.code, code)

    def test_defaults_and_fallbacks(self):
        config = load(support.document(automatic_analysis={
            "aws_region": "ap-northeast-2", "aiops_approval_table": "t-approvals"}))
        self.assertTrue(config.execution_history_enabled)
        self.assertEqual(config.execution_region, "ap-northeast-2")
        self.assertEqual(config.journal_log_group, DEFAULT_JOURNAL_LOG_GROUP)

    def test_trigger_only_keys_are_passed_through(self):
        """trigger 쪽 키는 설치기가 쓰지 않지만, 형식 계약(ARN 문자열)은 그대로 지킨다."""
        config = load(support.document(automatic_analysis=dict(
            BLOCK, harness_id=RUNTIME_ARN, trigger_image="repo@sha256:" + "b" * 64,
            trigger_remote_readonly_ack=RUNTIME_ARN,
            trigger_namespace="aiops", trigger_config_dir="/opt/aiops/config")))
        self.assertEqual(config.automatic_analysis["harness_id"], RUNTIME_ARN)
        self.assertEqual(config.automatic_analysis["trigger_remote_readonly_ack"], RUNTIME_ARN)
        self.assertEqual(config.automatic_analysis["trigger_namespace"], "aiops")
        self.assertEqual(config.automatic_analysis["trigger_config_dir"], "/opt/aiops/config")

    def test_readonly_ack_accepted_without_harness_id(self):
        """ack 만 지정해도 통과한다(설치기가 harness ARN 을 합성하지 않는다)."""
        config = load(support.document(automatic_analysis=dict(
            BLOCK, trigger_remote_readonly_ack=RUNTIME_ARN)))
        self.assertEqual(config.automatic_analysis["trigger_remote_readonly_ack"], RUNTIME_ARN)
        self.assertNotIn("harness_id", config.automatic_analysis)

    def test_readonly_ack_is_never_synthesised(self):
        config = load(support.document(automatic_analysis=dict(BLOCK, harness_id=RUNTIME_ARN)))
        self.assertNotIn("trigger_remote_readonly_ack", config.automatic_analysis)

    def test_key_set_matches_trigger_installer(self):
        from dbops_management.config import AUTOMATIC_ANALYSIS_KEYS
        self.assertEqual(len(AUTOMATIC_ANALYSIS_KEYS), 13)
        for key in ("trigger_namespace", "trigger_config_dir", "trigger_remote_readonly_ack"):
            self.assertIn(key, AUTOMATIC_ANALYSIS_KEYS)


class Tokens(unittest.TestCase):
    def test_env_values_empty_when_unconfigured(self):
        mapping = render.tokens(support.config(), "image@sha256:" + "a" * 64, "h", "c", "{}", "{}")
        self.assertEqual(mapping["RENDER_EXECUTION_REGION"], "")
        self.assertEqual(mapping["RENDER_APPROVAL_TABLE"], "")
        self.assertEqual(mapping["RENDER_JOURNAL_LOG_GROUP"], "")

    def test_env_values_filled_when_configured(self):
        config = support.config(automatic_analysis=BLOCK)
        mapping = render.tokens(config, "image@sha256:" + "a" * 64, "h", "c", "{}", "{}")
        self.assertEqual(mapping["RENDER_EXECUTION_REGION"], "ap-northeast-2")
        self.assertEqual(mapping["RENDER_APPROVAL_TABLE"], "aiops-approval-requests")
        self.assertEqual(mapping["RENDER_JOURNAL_LOG_GROUP"], "/aiops/action-executions")

    def test_metadata_records_history_state(self):
        class FakeBundle:
            hash = "0" * 64
            entries = {}

            def has(self, rel):
                return True

        metadata = json.loads(render.deploy_metadata_json(
            support.config(automatic_analysis=BLOCK), FakeBundle(), "image@sha256:" + "a" * 64))
        self.assertTrue(metadata["execution_history_enabled"])
        self.assertEqual(metadata["journal_log_group"], "/aiops/action-executions")


class LeastPrivilege(unittest.TestCase):
    def statements(self, config):
        return {item["Sid"]: item for item in provision.permission_policy(config)["Statement"]}

    def test_no_history_statements_when_unconfigured(self):
        sids = self.statements(support.config())
        self.assertNotIn("ExecutionJournalRead", sids)
        self.assertNotIn("ApprovalQueueRead", sids)

    def test_history_statements_scoped_to_resources(self):
        sids = self.statements(support.config(automatic_analysis=BLOCK))
        self.assertEqual(sids["ExecutionJournalRead"]["Action"], ["logs:FilterLogEvents"])
        self.assertEqual(
            sids["ExecutionJournalRead"]["Resource"],
            "arn:aws:logs:ap-northeast-2:111122223333:log-group:/aiops/action-executions:*")
        table_arn = "arn:aws:dynamodb:ap-northeast-2:111122223333:table/aiops-approval-requests"
        self.assertEqual(sids["ApprovalQueueRead"]["Resource"], table_arn)
        self.assertEqual(sorted(sids["ApprovalQueueRead"]["Action"]), ["dynamodb:GetItem", "dynamodb:Scan"])
        self.assertEqual(sids["ApprovalDecisionWriteOnApprovalTableOnly"]["Resource"], table_arn)
        key = sids["ApprovalTableKeyThroughDynamoDbOnly"]
        self.assertEqual(key["Resource"], "arn:aws:kms:ap-northeast-2:111122223333:key/*")
        self.assertEqual(key["Condition"], {"StringEquals": {
            "kms:ViaService": "dynamodb.ap-northeast-2.amazonaws.com",
            "kms:EncryptionContext:aws:dynamodb:tableName": "aiops-approval-requests"}})

    def test_no_wildcards_and_no_db_write_actions(self):
        policy = provision.permission_policy(support.config(automatic_analysis=BLOCK))
        for statement in policy["Statement"]:
            actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
            for action in actions:
                self.assertNotEqual(action, "*")
                self.assertFalse(action.endswith(":*"), action)
            if statement["Sid"] not in ("WhoAmI", "CloudWatchReadForDynamoDbTargets"):
                self.assertNotEqual(statement["Resource"], "*")
        rendered = json.dumps(policy)
        for forbidden in ("rds:", "secretsmanager:", "eks:", "iam:", "dynamodb:DeleteItem", "dynamodb:PutItem"):
            self.assertNotIn(forbidden, rendered)


if __name__ == "__main__":
    unittest.main()
