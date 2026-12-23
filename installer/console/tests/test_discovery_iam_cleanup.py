"""Discovery cleanup respects resource ownership and policy sharing."""
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import tempfile
import unittest

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("discovery_iam_cleanup", ROOT / "scripts/cleanup-discovery-iam.py")
CLEANUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLEANUP)
ACCOUNT = "123456789012"
ROLE = "demo-base-db-discovery-role"
POLICY = f"arn:aws:iam::{ACCOUNT}:policy/demo-db-discovery-policy"
TAGS = [{"Key": "Project", "Value": "demo"}, {"Key": "ManagedBy", "Value": "db-monitoring-platform"}]

# moto 용 가짜 자격 증명 (실제 값 아님)
FAKE_AWS_KEY_ID = "testing"
FAKE_AWS_SIGNING_KEY = "testing"


class DiscoveryIAMCleanup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.generated = Path(self.temp.name)
        (self.generated / "db-discovery-trust-policy.json").write_text("{}")
        self.iam = boto3.Session(aws_access_key_id=FAKE_AWS_KEY_ID, aws_secret_access_key=FAKE_AWS_SIGNING_KEY,
                                 region_name="ap-northeast-2").client("iam")

    def run_cleanup(self):
        CLEANUP.cleanup(self.iam, ACCOUNT, "demo", "base", self.generated)

    def test_no_install_record_makes_no_aws_calls(self):
        (self.generated / "db-discovery-trust-policy.json").unlink()
        with Stubber(self.iam):
            self.run_cleanup()

    def test_foreign_role_is_preserved(self):
        with Stubber(self.iam) as stub:
            stub.add_response("get_role", {"Role": {
                "Path": "/", "RoleName": ROLE, "RoleId": "AROATESTROLE000000000",
                "Arn": f"arn:aws:iam::{ACCOUNT}:role/{ROLE}", "CreateDate": datetime.now(timezone.utc),
                "Tags": [{"Key": "Project", "Value": "other"}]}}, {"RoleName": ROLE})
            with self.assertRaisesRegex(ValueError, "소유권 태그"):
                self.run_cleanup()
            stub.assert_no_pending_responses()

    def test_policy_used_as_boundary_is_preserved(self):
        with Stubber(self.iam) as stub:
            stub.add_client_error("get_role", service_error_code="NoSuchEntity",
                                  expected_params={"RoleName": ROLE})
            stub.add_response("get_policy", {"Policy": {
                "Arn": POLICY, "Tags": TAGS, "AttachmentCount": 0, "PermissionsBoundaryUsageCount": 1}},
                {"PolicyArn": POLICY})
            self.run_cleanup()
            stub.assert_no_pending_responses()

    def test_owned_policy_versions_are_removed(self):
        with Stubber(self.iam) as stub:
            stub.add_client_error("get_role", service_error_code="NoSuchEntity",
                                  expected_params={"RoleName": ROLE})
            stub.add_response("get_policy", {"Policy": {
                "Arn": POLICY, "Tags": TAGS, "AttachmentCount": 0, "PermissionsBoundaryUsageCount": 0}},
                {"PolicyArn": POLICY})
            stub.add_response("list_policy_versions", {"Versions": [
                {"VersionId": "v1", "IsDefaultVersion": False}, {"VersionId": "v2", "IsDefaultVersion": True}]},
                {"PolicyArn": POLICY})
            stub.add_response("delete_policy_version", {}, {"PolicyArn": POLICY, "VersionId": "v1"})
            stub.add_response("delete_policy", {}, {"PolicyArn": POLICY})
            self.run_cleanup()
            stub.assert_no_pending_responses()

    def test_dry_run_plans_owned_policy_after_owned_role_detach(self):
        from contextlib import redirect_stdout
        from io import StringIO

        output = StringIO()
        with Stubber(self.iam) as stub:
            stub.add_response("get_role", {"Role": {
                "Path": "/", "RoleName": ROLE, "RoleId": "AROATESTROLE000000000",
                "Arn": f"arn:aws:iam::{ACCOUNT}:role/{ROLE}", "CreateDate": datetime.now(timezone.utc),
                "Tags": TAGS}}, {"RoleName": ROLE})
            stub.add_response("list_attached_role_policies", {"AttachedPolicies": [
                {"PolicyName": "discovery", "PolicyArn": POLICY}]}, {"RoleName": ROLE})
            stub.add_response("list_role_policies", {"PolicyNames": []}, {"RoleName": ROLE})
            stub.add_response("get_policy", {"Policy": {
                "Arn": POLICY, "Tags": TAGS, "AttachmentCount": 1, "PermissionsBoundaryUsageCount": 0}},
                {"PolicyArn": POLICY})
            stub.add_response("list_policy_versions", {"Versions": [
                {"VersionId": "v1", "IsDefaultVersion": True}]}, {"PolicyArn": POLICY})
            with redirect_stdout(output):
                CLEANUP.cleanup(self.iam, ACCOUNT, "demo", "base", self.generated, dry_run=True)
            stub.assert_no_pending_responses()
        self.assertIn("정리 계획: 자동 발견 정책", output.getvalue())
        self.assertNotIn("정책 보존", output.getvalue())

    def test_dry_run_preserves_policy_with_another_attachment(self):
        from contextlib import redirect_stdout
        from io import StringIO

        output = StringIO()
        with Stubber(self.iam) as stub:
            stub.add_response("get_role", {"Role": {
                "Path": "/", "RoleName": ROLE, "RoleId": "AROATESTROLE000000000",
                "Arn": f"arn:aws:iam::{ACCOUNT}:role/{ROLE}", "CreateDate": datetime.now(timezone.utc),
                "Tags": TAGS}}, {"RoleName": ROLE})
            stub.add_response("list_attached_role_policies", {"AttachedPolicies": [
                {"PolicyName": "discovery", "PolicyArn": POLICY}]}, {"RoleName": ROLE})
            stub.add_response("list_role_policies", {"PolicyNames": []}, {"RoleName": ROLE})
            stub.add_response("get_policy", {"Policy": {
                "Arn": POLICY, "Tags": TAGS, "AttachmentCount": 2, "PermissionsBoundaryUsageCount": 0}},
                {"PolicyArn": POLICY})
            with redirect_stdout(output):
                CLEANUP.cleanup(self.iam, ACCOUNT, "demo", "base", self.generated, dry_run=True)
            stub.assert_no_pending_responses()
        self.assertIn("연결된 다른 역할", output.getvalue())
        self.assertNotIn("정리 계획: 자동 발견 정책", output.getvalue())

    def test_access_denied_is_not_missing(self):
        with Stubber(self.iam) as stub:
            stub.add_client_error("get_role", service_error_code="AccessDenied",
                                  expected_params={"RoleName": ROLE})
            with self.assertRaises(ClientError):
                self.run_cleanup()
            stub.assert_no_pending_responses()
