"""A partial AI deployment must not become healthy solely from resource existence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from botocore.exceptions import ClientError

from test_console import server
from ai_ownership import OWNER_TAG, token_for


class AiInstallationStateTests(unittest.TestCase):
    def probe(self, *, missing_function=False, missing_runtime=False, denied=False,
              result=None, owned=False, external=False):
        session = Mock(region_name="ap-northeast-2")
        client = session.client.return_value
        client.get_function.return_value = {"Configuration": {
            "State": "Active", "LastUpdateStatus": "Successful",
            "Environment": {"Variables": {"HARNESS_ID":
                "arn:aws:bedrock-agentcore:ap-northeast-2:123456789012:runtime/fixture"}},
        }, "Tags": {} if external else {OWNER_TAG: token_for("123456789012|ap-northeast-2|fixture")}}
        client.get_agent_runtime.return_value = {"status": "READY"}
        if missing_function or denied:
            client.get_function.side_effect = ClientError(
                {"Error": {"Code": "AccessDeniedException" if denied else "ResourceNotFoundException",
                           "Message": "fixture"}}, "GetFunction")
        if missing_runtime:
            client.get_agent_runtime.side_effect = ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "fixture"}}, "GetAgentRuntime")
        config = {"project_name": "fixture", "aws_account_id": "123456789012",
                  "aws_region": "ap-northeast-2", "eks": {"cluster_name": "fixture-eks"}}
        jobs = [] if result is None else [{"id": "failed", "status": "failed", "result": result,
            "meta": {"addon": "ai-agent", "action": "deploy", "project": "fixture"}}]
        with tempfile.TemporaryDirectory() as tmp:
            if owned:
                marker = Path(tmp) / ".generated" / "console-ai-owner"
                marker.parent.mkdir()
                marker.write_text("123456789012|ap-northeast-2|fixture\n")
            return server.addons.status(session, tmp, config, data_dir=tmp, jobs=jobs)["ai-agent"]

    def test_missing_function_after_preflight_failure_is_not_installed(self):
        state = self.probe(missing_function=True, result={"stage": "AI 에이전트 사전 조건 확인"})
        self.assertEqual(state["state"], "off")
        self.assertIs(state["installed"], False)
        self.assertEqual(state["last_job"]["status"], "failed")

    def test_failed_preflight_preserves_healthy_existing_installation(self):
        state = self.probe(result={"changes_started": False, "stage": "AI 에이전트 사전 조건 확인"})
        self.assertEqual(state["state"], "on")
        self.assertIs(state["installed"], True)

    def test_other_agent_is_not_this_installations_addon(self):
        state = self.probe(external=True, owned=True)
        self.assertEqual(state["state"], "off")
        self.assertIs(state["installed"], False)
        self.assertIs(state["external"], True)

    def test_incomplete_wizard_does_not_break_addon_status(self):
        session = Mock(region_name="ap-northeast-2")
        session.client.return_value.get_function.return_value = {
            "Configuration": {}, "Tags": {OWNER_TAG: token_for("123456789012|ap-northeast-2|fixture")}}
        with tempfile.TemporaryDirectory() as tmp:
            state = server.addons.status(session, tmp, {})["ai-agent"]
        self.assertEqual(state["state"], "unknown")
        self.assertIsNone(state["installed"])
        session.client.return_value.get_agent_runtime.assert_not_called()

    def test_missing_runtime_is_a_broken_installed_connection(self):
        state = self.probe(missing_runtime=True)
        self.assertEqual(state["state"], "degraded")
        self.assertIs(state["installed"], True)

    def test_failed_partial_install_without_function_needs_cleanup_but_is_not_installed(self):
        state = self.probe(missing_function=True, owned=True, result={"changes_started": True})
        self.assertEqual(state["state"], "degraded")
        self.assertIs(state["installed"], False)

    def test_read_access_failure_remains_unknown(self):
        state = self.probe(denied=True, result={"changes_started": True})
        self.assertEqual(state["state"], "unknown")
        self.assertIsNone(state["installed"])

    def test_active_function_after_failed_permission_setup_is_degraded(self):
        session = Mock(region_name="ap-northeast-2")
        session.client.return_value.get_function.return_value = {"Configuration": {
            "State": "Active", "LastUpdateStatus": "Successful",
            "Environment": {"Variables": {"HARNESS_ID":
                "arn:aws:bedrock-agentcore:ap-northeast-2:123456789012:runtime/fixture"}},
        }, "Tags": {OWNER_TAG: token_for("123456789012|ap-northeast-2|fixture")}}
        session.client.return_value.get_agent_runtime.return_value = {"status": "READY"}
        config = {"project_name": "fixture", "aws_account_id": "123456789012",
                  "aws_region": "ap-northeast-2", "eks": {"cluster_name": "fixture-eks"}}
        with tempfile.TemporaryDirectory() as tmp:
            result = server.addons.status(session, tmp, config, data_dir=tmp, jobs=[{
                "id": "failed-policy-attachment", "status": "failed",
                "meta": {"addon": "ai-agent", "action": "deploy", "project": "fixture"},
            }])
        self.assertEqual(result["ai-agent"]["state"], "degraded")
        self.assertEqual(result["ai-agent"]["last_job"]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
