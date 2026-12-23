"""An installer must never adopt or remove the team agent by resource name."""
import importlib.util
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from test_console import server
from ai_ownership import OwnerGuard, OWNER_TAG, marker_owner, token_for
from operations import Operations

ROOT = Path(__file__).resolve().parents[2]
REGION, ACCOUNT, PROJECT = "ap-northeast-2", "123456789012", "fixture"
OWNER = f"{ACCOUNT}|{REGION}|{PROJECT}"
TOKEN = token_for(OWNER)
ROLE = f"arn:aws:iam::{ACCOUNT}:role/aiops-lambda-role"
POLICY = f"arn:aws:iam::{ACCOUNT}:policy/aiops-agent-policy"

# moto 용 가짜 자격 증명 (실제 값 아님)
FAKE_AWS_KEY_ID = "testing"
FAKE_AWS_SIGNING_KEY = "testing"


class OwnershipTests(unittest.TestCase):
    def client(self, name):
        return boto3.Session(aws_access_key_id=FAKE_AWS_KEY_ID, aws_secret_access_key=FAKE_AWS_SIGNING_KEY,
                             region_name=REGION).client(name)

    def guard(self, name, client):
        guard = object.__new__(OwnerGuard)
        guard.owner, guard.token = OWNER, TOKEN
        guard.region, guard.account, guard.partition = REGION, ACCOUNT, "aws"
        guard.clients = {name: client}
        return guard

    def test_existing_lambda_needs_cloud_tag_even_with_matching_name(self):
        client = self.client("lambda")
        with Stubber(client) as stub:
            stub.add_response("get_function", {"Configuration": {"Role": ROLE}},
                              {"FunctionName": "aiops-invoke-harness"})
            with self.assertRaisesRegex(ValueError, "소유권 충돌"):
                self.guard("lambda", client).function()
            stub.assert_no_pending_responses()

    def test_owned_lambda_still_rejects_team_execution_role(self):
        client = self.client("lambda")
        with Stubber(client) as stub:
            stub.add_response("get_function", {"Configuration": {
                "Role": f"arn:aws:iam::{ACCOUNT}:role/aiops-lambda-execution-role"},
                "Tags": {OWNER_TAG: TOKEN}}, {"FunctionName": "aiops-invoke-harness"})
            with self.assertRaisesRegex(ValueError, "다른 설치"):
                self.guard("lambda", client).function()

    def test_owned_lambda_can_be_updated_and_missing_lambda_can_be_created(self):
        client = self.client("lambda")
        with Stubber(client) as stub:
            stub.add_response("get_function", {"Configuration": {"Role": ROLE},
                "Tags": {OWNER_TAG: TOKEN}}, {"FunctionName": "aiops-invoke-harness"})
            stub.add_client_error("get_function", service_error_code="ResourceNotFoundException",
                                  expected_params={"FunctionName": "aiops-invoke-harness"})
            guard = self.guard("lambda", client)
            self.assertEqual(guard.function()["Role"], ROLE)
            self.assertIsNone(guard.function())

    def test_read_denial_never_means_resource_is_missing(self):
        client = self.client("lambda")
        with Stubber(client) as stub:
            stub.add_client_error("get_function", service_error_code="AccessDeniedException",
                                  expected_params={"FunctionName": "aiops-invoke-harness"})
            with self.assertRaises(ClientError):
                self.guard("lambda", client).function()

    def test_lambda_tag_permission_failure_is_not_missing_ownership(self):
        client = self.client("lambda")
        with Stubber(client) as stub:
            stub.add_response("get_function", {"Configuration": {"Role": ROLE},
                "TagsError": {"ErrorCode": "AccessDeniedException",
                              "Message": "Access denied while retrieving the function tags. The caller is not authorized to perform lambda:ListTags."}},
                {"FunctionName": "aiops-invoke-harness"})
            with self.assertRaisesRegex(ValueError, "태그를 조회하지 못"):
                self.guard("lambda", client).function()

    def test_shared_policy_update_is_blocked_after_ownership_check(self):
        client = self.client("iam")
        with Stubber(client) as stub:
            stub.add_response("get_policy", {"Policy": {"Arn": POLICY}}, {"PolicyArn": POLICY})
            stub.add_response("list_policy_tags", {"Tags": [{"Key": OWNER_TAG, "Value": TOKEN}]},
                              {"PolicyArn": POLICY})
            stub.add_response("list_entities_for_policy", {"PolicyRoles": [
                {"RoleName": "aiops-lambda-role", "RoleId": "AROATESTOWNROLE000000"},
                {"RoleName": "aiops-lambda-execution-role", "RoleId": "AROATESTTEAMROLE00000"}]},
                {"PolicyArn": POLICY})
            with self.assertRaisesRegex(ValueError, "공유 정책"):
                self.guard("iam", client).policy()

    def test_foreign_layer_version_is_preserved(self):
        client = self.client("lambda")
        with Stubber(client) as stub:
            stub.add_response("list_layer_versions", {"LayerVersions": [
                {"Version": 1, "Description": f"{OWNER_TAG}={TOKEN}"},
                {"Version": 2, "Description": "team agent"}]}, {"LayerName": "aiops-dependencies"})
            with self.assertRaisesRegex(ValueError, "버전 2"):
                self.guard("lambda", client).layers()

    def test_owned_layers_are_selected_for_cleanup(self):
        client = self.client("lambda")
        with Stubber(client) as stub:
            stub.add_response("list_layer_versions", {"LayerVersions": [
                {"Version": 3, "Description": f"{OWNER_TAG}={TOKEN}"}]},
                {"LayerName": "aiops-dependencies"})
            self.assertEqual(self.guard("lambda", client).layers(), [3])

    def test_unowned_s3_config_is_not_overwritten(self):
        client = self.client("s3")
        bucket = f"aiops-config-{ACCOUNT}-{REGION}"
        with Stubber(client) as stub:
            stub.add_response("get_bucket_tagging", {"TagSet": []},
                              {"Bucket": bucket, "ExpectedBucketOwner": ACCOUNT})
            with self.assertRaisesRegex(ValueError, "소유권 충돌"):
                self.guard("s3", client).bucket()

    def test_s3_denied_or_missing_tags_cannot_be_treated_as_missing_bucket(self):
        client = self.client("s3")
        for error in ("AccessDenied", "NoSuchTagSet"):
            with self.subTest(error=error), Stubber(client) as stub:
                stub.add_client_error("get_bucket_tagging", service_error_code=error,
                    expected_params={"Bucket": f"aiops-config-{ACCOUNT}-{REGION}", "ExpectedBucketOwner": ACCOUNT})
                with self.assertRaises(ClientError):
                    self.guard("s3", client).bucket()

    def test_dynamodb_reads_paginated_tags_before_allowing_cleanup(self):
        client = self.client("dynamodb")
        arn = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/aiops-reports"
        with Stubber(client) as stub:
            stub.add_response("describe_table", {"Table": {"TableArn": arn}}, {"TableName": "aiops-reports"})
            stub.add_response("list_tags_of_resource", {"Tags": [], "NextToken": "more"},
                              {"ResourceArn": arn})
            stub.add_response("list_tags_of_resource", {"Tags": [{"Key": OWNER_TAG, "Value": TOKEN}]},
                              {"ResourceArn": arn, "NextToken": "more"})
            self.assertEqual(self.guard("dynamodb", client).table("aiops-reports"), arn)

    def test_fresh_install_checks_entire_resource_family_without_mutations(self):
        names = ("lambda", "iam", "events", "dynamodb", "sns", "sqs", "s3")
        clients = {name: self.client(name) for name in names}
        with ExitStack() as stack:
            stubs = {name: stack.enter_context(Stubber(client)) for name, client in clients.items()}
            stubs["lambda"].add_client_error("get_function", service_error_code="ResourceNotFoundException",
                expected_params={"FunctionName": "aiops-invoke-harness"})
            stubs["lambda"].add_response("list_layer_versions", {"LayerVersions": []},
                {"LayerName": "aiops-dependencies"})
            stubs["iam"].add_client_error("get_policy", service_error_code="NoSuchEntity",
                expected_params={"PolicyArn": POLICY})
            for name in ("aiops-alarm-to-agent", "aiops-scheduled-health-check"):
                stubs["events"].add_client_error("describe_rule", service_error_code="ResourceNotFoundException",
                    expected_params={"Name": name})
            for name in ("aiops-approvals", "aiops-reports"):
                stubs["dynamodb"].add_client_error("describe_table", service_error_code="ResourceNotFoundException",
                    expected_params={"TableName": name})
            stubs["sns"].add_client_error("get_topic_attributes", service_error_code="NotFound",
                expected_params={"TopicArn": f"arn:aws:sns:{REGION}:{ACCOUNT}:aiops-reports"})
            stubs["sqs"].add_client_error("get_queue_url", service_error_code="QueueDoesNotExist",
                expected_params={"QueueName": "aiops-dlq"})
            stubs["s3"].add_client_error("get_bucket_tagging", service_error_code="NoSuchBucket",
                expected_params={"Bucket": f"aiops-config-{ACCOUNT}-{REGION}", "ExpectedBucketOwner": ACCOUNT})
            guard = self.guard("lambda", clients["lambda"])
            guard.clients = clients
            resources = guard.check()
            self.assertEqual(resources, {"function": None, "policy": None, "layers": [],
                "rules": {"aiops-alarm-to-agent": None, "aiops-scheduled-health-check": None},
                "tables": {"aiops-approvals": None, "aiops-reports": None},
                "topic": None, "queue": None, "bucket": None})
            for stub in stubs.values():
                stub.assert_no_pending_responses()

    def test_foreign_queue_is_rejected_without_policy_update(self):
        client = self.client("sqs")
        url = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/aiops-dlq"
        with Stubber(client) as stub:
            stub.add_response("get_queue_url", {"QueueUrl": url}, {"QueueName": "aiops-dlq"})
            stub.add_response("list_queue_tags", {"Tags": {OWNER_TAG: "another-owner"}}, {"QueueUrl": url})
            with self.assertRaisesRegex(ValueError, "소유권 충돌"):
                self.guard("sqs", client).queue()

    def test_foreign_event_rule_is_rejected_without_disabling_it(self):
        client = self.client("events")
        arn = f"arn:aws:events:{REGION}:{ACCOUNT}:rule/aiops-alarm-to-agent"
        with Stubber(client) as stub:
            stub.add_response("describe_rule", {"Arn": arn}, {"Name": "aiops-alarm-to-agent"})
            stub.add_response("list_tags_for_resource", {"Tags": []}, {"ResourceARN": arn})
            with self.assertRaisesRegex(ValueError, "소유권 충돌"):
                self.guard("events", client).rule("aiops-alarm-to-agent")

    def test_foreign_report_topic_is_not_claimed(self):
        client = self.client("sns")
        arn = f"arn:aws:sns:{REGION}:{ACCOUNT}:aiops-reports"
        with Stubber(client) as stub:
            stub.add_response("get_topic_attributes", {"Attributes": {}}, {"TopicArn": arn})
            stub.add_response("list_tags_for_resource", {"Tags": []}, {"ResourceArn": arn})
            with self.assertRaisesRegex(ValueError, "소유권 충돌"):
                self.guard("sns", client).topic()

    def test_missing_cleanup_marker_stops_before_any_aws_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Mock()
            with self.assertRaisesRegex(ValueError, "소유권 기록"):
                OwnerGuard.from_marker(session, REGION, tmp)
            session.client.assert_not_called()

    def test_wrong_account_and_region_do_not_reuse_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / ".generated/console-ai-owner"
            marker.parent.mkdir()
            marker.write_text(OWNER)
            with self.assertRaisesRegex(ValueError, "리전"):
                OwnerGuard.from_marker(Mock(), "us-east-1", tmp)
            session = Mock()
            session.client.return_value.get_caller_identity.return_value = {
                "Account": "999999999999", "Arn": "arn:aws:sts::999999999999:assumed-role/admin/test"}
            with self.assertRaisesRegex(ValueError, "계정"):
                OwnerGuard.from_marker(session, REGION, tmp)

    def test_cleanup_conflict_has_no_destructive_api_calls(self):
        spec = importlib.util.spec_from_file_location(
            "cleanup_ownership_test", ROOT / "ai-agent/setup/cleanup_resources.py")
        cleanup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cleanup)
        session = Mock()
        guard = Mock()
        guard.check.side_effect = ValueError("소유권 충돌")
        with patch.object(cleanup.OwnerGuard, "from_marker", return_value=guard):
            with self.assertRaisesRegex(ValueError, "소유권 충돌"):
                cleanup.cleanup(session, REGION, ROOT)
        session.client.assert_not_called()

    def test_console_conflict_never_launches_setup_or_records_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = object.__new__(Operations)
            runner.repo, runner.region, runner.account, runner.project = Path(tmp), REGION, ACCOUNT, PROJECT
            runner.session = Mock()
            runner.request = {"harness_id": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/fixture",
                              "operation_mode": "report_only"}
            runner.clients = {"iam": Mock(), "bedrock-agentcore-control": Mock()}
            runner.clients["bedrock-agentcore-control"].get_agent_runtime.return_value = {"status": "READY"}
            runner.result, runner.base_ready, runner.command = {"checks": []}, Mock(), Mock()
            with patch("ai_ownership.OwnerGuard") as factory:
                factory.return_value.check.side_effect = ValueError("소유권 충돌")
                with self.assertRaisesRegex(ValueError, "소유권 충돌"):
                    runner.ai()
            runner.command.assert_not_called()
            self.assertFalse(runner.result["changes_started"])
            self.assertFalse((runner.repo / ".generated/console-ai-owner").exists())


if __name__ == "__main__":
    unittest.main()
