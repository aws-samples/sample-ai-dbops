"""Cleanup must report AWS failures and preserve unrelated subscriptions/roles."""
import importlib.util
from pathlib import Path
import unittest

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("ai_cleanup", ROOT / "ai-agent/setup/cleanup_resources.py")
CLEANUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLEANUP)

# moto 용 가짜 자격 증명 (실제 값 아님)
FAKE_AWS_KEY_ID = "testing"
FAKE_AWS_SIGNING_KEY = "testing"


class AICleanup(unittest.TestCase):
    def client(self, service):
        return boto3.Session(aws_access_key_id=FAKE_AWS_KEY_ID, aws_secret_access_key=FAKE_AWS_SIGNING_KEY,
                             region_name="ap-northeast-2").client(service)

    def test_permission_denial_is_not_absence(self):
        client = self.client("events")
        with Stubber(client) as stub:
            stub.add_client_error("disable_rule", service_error_code="AccessDeniedException",
                                  expected_params={"Name": "aiops-alarm-to-agent"})
            with self.assertRaises(ClientError):
                CLEANUP.remove_rule(client, "aiops-alarm-to-agent")
            stub.assert_no_pending_responses()

    def test_missing_rule_is_idempotent(self):
        client = self.client("events")
        with Stubber(client) as stub:
            stub.add_client_error("disable_rule", service_error_code="ResourceNotFoundException",
                                  expected_params={"Name": "aiops-alarm-to-agent"})
            CLEANUP.remove_rule(client, "aiops-alarm-to-agent")
            stub.assert_no_pending_responses()

    def test_partial_target_removal_stops_cleanup(self):
        client = self.client("events")
        with Stubber(client) as stub:
            stub.add_response("disable_rule", {}, {"Name": "aiops-alarm-to-agent"})
            stub.add_response("list_targets_by_rule", {"Targets": [{
                "Id": "target", "Arn": "arn:aws:lambda:ap-northeast-2:123456789012:function:aiops-invoke-harness"}]},
                {"Rule": "aiops-alarm-to-agent"})
            stub.add_response("remove_targets", {"FailedEntryCount": 1, "FailedEntries": [{
                "TargetId": "target", "ErrorCode": "InternalException", "ErrorMessage": "retry later"}]},
                {"Rule": "aiops-alarm-to-agent", "Ids": ["target"]})
            with self.assertRaisesRegex(RuntimeError, "target removal failed"):
                CLEANUP.remove_rule(client, "aiops-alarm-to-agent")
            stub.assert_no_pending_responses()

    def test_other_policy_attachments_preserved(self):
        client = self.client("iam")
        arn = "arn:aws:iam::123456789012:policy/aiops-agent-policy"
        with Stubber(client) as stub:
            stub.add_response("get_policy", {"Policy": {"Arn": arn}}, {"PolicyArn": arn})
            stub.add_response("list_entities_for_policy", {"PolicyRoles": [
                {"RoleName": "aiops-lambda-role", "RoleId": "AROATESTOWNROLE000000"},
                {"RoleName": "another-application", "RoleId": "AROATESTOTHERROLE0000"}]},
                {"PolicyArn": arn})
            stub.add_response("detach_role_policy", {},
                              {"RoleName": "aiops-lambda-role", "PolicyArn": arn})
            CLEANUP.remove_policy(client, arn, "aiops-lambda-role")
            stub.assert_no_pending_responses()

    def test_only_owned_lambda_subscription_removed(self):
        client = self.client("sns")
        topic = "arn:aws:sns:ap-northeast-2:123456789012:monitoring-alerts"
        fn = "arn:aws:lambda:ap-northeast-2:123456789012:function:aiops-invoke-harness"
        sub = topic + ":12345678-1234-1234-1234-123456789012"
        with Stubber(client) as stub:
            stub.add_response("list_subscriptions_by_topic", {"Subscriptions": [
                {"Protocol": "lambda", "Endpoint": fn, "SubscriptionArn": sub},
                {"Protocol": "sqs", "Endpoint": "arn:aws:sqs:ap-northeast-2:123456789012:other",
                 "SubscriptionArn": topic + ":other"}]}, {"TopicArn": topic})
            stub.add_response("unsubscribe", {}, {"SubscriptionArn": sub})
            CLEANUP.remove_alert_subscription(client, topic, fn)
            stub.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
