"""Lifecycle acceptance: no success before rollout, SDK or prerequisite checks."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_console import server, good_draft
from operations import Operations, write_json
from kube import KubeError


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.session = Mock(region_name="us-west-2")
        self.clients = {}
        self.session.client.side_effect = lambda name, **kw: self.clients.setdefault(name, Mock())
        self.session.client("sts").get_caller_identity.return_value = {
            "Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/Installer/session"}
        self.kube = Mock()
        self.config = {"project_name": "demo", "aws_account_id": "123456789012", "aws_region": "us-west-2",
                       "eks": {"cluster_name": "base"}}
        self.request = {"config": self.config, "addon": "app-registration", "action": "instrument",
                        "cluster": "apps", "workload": {"kind": "deployment", "namespace": "demo",
                                                     "name": "api", "language": "python"}}
        self.runner = Operations(self.session, self.data, self.data, self.request, self.kube)
        self.clients["eks"].describe_cluster.return_value = {"cluster": {"status": "ACTIVE"}}
        self.clients["eks"].describe_addon.return_value = {
            "addon": {"status": "ACTIVE", "addonVersion": "v7.0.1-eksbuild.1"}}

    def app(self, sdk=True, ready=True, replicas=1):
        workload = {"spec": {"replicas": replicas, "selector": {"matchLabels": {"app": "api"}}}}
        pod = {"metadata": {"name": "api-1"}, "spec": {"initContainers": [
            {"name": "opentelemetry-auto-instrumentation-python"}] if sdk else []},
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}}
        self.kube.run.side_effect = ["deployment.apps/api\n", "", json.dumps(workload),
                                    json.dumps({"items": [pod] if replicas else []})]

    def test_patch_without_sdk_is_failure(self):
        self.app(sdk=False)
        with self.assertRaisesRegex(ValueError, "SDK"):
            self.runner.execute()
        self.assertNotEqual(self.runner.result["status"], "succeeded")

    def test_rollout_failure_is_not_success(self):
        self.kube.run.side_effect = ["deployment.apps/api", KubeError("progress deadline exceeded")]
        with self.assertRaises(KubeError):
            self.runner.execute()
        self.assertNotEqual(self.runner.result["status"], "succeeded")

    def test_ready_pod_with_injected_sdk_is_recorded(self):
        self.app()
        result = self.runner.execute()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["resources"][0]["pods"][0]["languages"], ["python"])

    def test_zero_replicas_is_waiting_not_verified_ready(self):
        self.app(replicas=0)
        result = self.runner.execute()
        self.assertEqual(result["resources"][0]["state"], "waiting")
        self.assertIn("복제본이 0개", result["summary"])

    def test_uninstrument_requires_injected_sdk_to_disappear(self):
        self.request["workload"]["language"] = None
        self.app(sdk=True)
        with self.assertRaisesRegex(ValueError, "SDK"):
            self.runner.execute()

    def test_api_timeout_prevents_patching(self):
        self.kube.run.side_effect = KubeError("timeout")
        with self.assertRaisesRegex(ValueError, "클러스터 접근 준비"):
            self.runner.execute()
        self.kube.set_language.assert_not_called()

    def test_active_addon_with_signals_disabled_is_rejected(self):
        self.clients["eks"].describe_addon.return_value["addon"]["configurationValues"] = json.dumps(
            {"agent": {"config": {"logs": {"metrics_collected": {"kubernetes": {}}}}}})
        with self.assertRaisesRegex(ValueError, "활성 설정"):
            self.runner.addon_ready("apps")

    def test_failed_configuration_apply_preserves_applied_snapshot(self):
        before = {"config": {"old": True}}
        write_json(self.data / "applied-config.json", before)
        self.request.update(addon="network", action="apply", config_file="unused")
        self.runner.base_ready = Mock()
        self.runner.command = Mock(side_effect=RuntimeError("DB connection failed"))
        with self.assertRaises(RuntimeError):
            self.runner.execute()
        self.assertEqual(json.loads((self.data / "applied-config.json").read_text()), before)
        self.runner.base_ready.assert_called_once_with(allow_unhealthy=True)

    def test_wizard_apply_runs_the_same_configuration_apply(self):
        self.request.update(addon="base-config", action="apply", config_file="requested.yaml")
        self.runner.apply_config = Mock()
        self.assertEqual(self.runner.execute()["status"], "succeeded")
        self.runner.apply_config.assert_called_once_with()

    def test_repair_allows_unhealthy_pods_but_completion_still_requires_health(self):
        write_json(self.data / "deployed.json", self.config)
        self.kube.run.return_value = '{"items":[]}'
        with patch("operations.pod_summary", return_value={"state": "degraded", "ready": 1, "total": 2}):
            self.assertEqual(self.runner.base_ready(allow_unhealthy=True), "base")
            with self.assertRaisesRegex(ValueError, "Pod 1/2"):
                self.runner.base_ready()

    def test_storage_shrink_is_rejected_before_deployment(self):
        self.config["backend"] = {"type": "eks", "eks": {"prometheus_storage": "8Gi"}}
        self.runner.base_ready = Mock(return_value="base")
        self.runner.command = Mock()
        self.kube.run.return_value = json.dumps({"spec": {
            "resources": {"requests": {"storage": "15360Mi"}}}})
        with self.assertRaisesRegex(ValueError, "축소할 수 없습니다"):
            self.runner.apply_config()
        self.runner.command.assert_not_called()
        self.assertFalse((self.data / "applied-config.json").exists())

    def test_storage_growth_can_apply(self):
        self.config["backend"] = {"type": "eks", "eks": {"prometheus_storage": "20Gi"}}
        self.request["config_file"] = "requested.yaml"
        self.runner.base_ready = Mock(return_value="base")
        self.runner.command = Mock()
        self.kube.run.return_value = json.dumps({"spec": {
            "resources": {"requests": {"storage": "15Gi"}}}})
        self.runner.apply_config()
        self.runner.command.assert_called_once()
        self.assertEqual(json.loads((self.data / "applied-config.json").read_text())["config"]["backend"],
                         self.config["backend"])

    def test_wizard_preflight_rejects_storage_shrink(self):
        draft = good_draft()
        draft["eks"]["mode"] = "existing"
        draft["backend"] = {"type": "eks", "prometheus_storage": "8Gi", "retention": "4d"}
        deployed = self.data / "deployed.json"
        deployed.write_text("{}")
        self.kube.run.side_effect = ["db-monitoring", json.dumps({"spec": {
            "resources": {"requests": {"storage": "15Gi"}}}})]
        with patch.object(server, "DEPLOYED", deployed), patch.object(server, "kube", return_value=self.kube), \
                patch.object(server.configgen, "validate", return_value=[]):
            issues = server.preflight(draft)
        self.assertTrue(any("축소할 수 없습니다" in item["message"] for item in issues))

    def test_missing_base_installation_prevents_addon(self):
        self.request.update(addon="app-signals", action="deploy", clusters=["apps"])
        with self.assertRaisesRegex(ValueError, "기본 설치 기록"):
            self.runner.execute()
        self.clients["eks"].describe_addon.assert_not_called()

    def test_account_mismatch_stops_before_mutations(self):
        self.config["aws_account_id"] = "000000000000"
        with self.assertRaisesRegex(ValueError, "계정"):
            Operations(self.session, self.data, self.data, self.request, self.kube)

    def test_operation_uses_immutable_configuration(self):
        jobs = Mock()
        jobs.start.return_value = {"id": "test"}
        with patch.multiple(server, DATA=self.data, DRAFT=self.data/"draft.json", CONFIG=self.data/"config.yaml", JOBS=jobs):
            server.save_draft(good_draft())
            server.start_operation("central-sync", "status", "status")
            request_path = Path(jobs.start.call_args.args[2][-1])
            request = json.loads(request_path.read_text())
            snapshot = Path(request["config_file"]).read_text()
            server.CONFIG.write_text("changed")
            self.assertEqual(Path(request["config_file"]).read_text(), snapshot)
            self.assertEqual(jobs.start.call_args.kwargs["meta"]["addon"], "central-sync")

    def test_cross_account_checks_use_discovery_role_not_installer(self):
        self.config["monitoring"] = {"auto_discovery": {"accounts": [{
            "account_id": "999999999999",
            "role_arn": "arn:aws:iam::999999999999:role/DBMonitoringTargetRole",
            "regions": ["us-west-2"]}]}}
        self.runner.base_ready = Mock(return_value="base")
        role = "arn:aws:iam::123456789012:role/demo-base-db-discovery-role"
        self.kube.run.side_effect = [
            json.dumps({"metadata": {"annotations": {"eks.amazonaws.com/role-arn": role}}}),
            "short-lived-test-token"]
        self.clients["sts"].assume_role_with_web_identity.return_value = {
            "Credentials": {"AccessKeyId": "discovery", "SecretAccessKey": "test", "SessionToken": "test"}}
        discovery, target = Mock(), Mock()
        discovery.client.return_value.assume_role.return_value = {
            "Credentials": {"AccessKeyId": "target", "SecretAccessKey": "test", "SessionToken": "test"}}
        target.client.return_value.get_caller_identity.return_value = {"Account": "999999999999"}
        target.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"DBInstances": [], "CacheClusters": []}]
        with patch("operations.boto3.Session", side_effect=[discovery, target]):
            self.runner.verify_accounts()
        self.clients["sts"].assume_role.assert_not_called()
        discovery.client.return_value.assume_role.assert_called_once_with(
            RoleArn="arn:aws:iam::999999999999:role/DBMonitoringTargetRole",
            RoleSessionName="dbmon-console-verify", DurationSeconds=900,
            ExternalId="db-monitoring-999999999999")
        self.assertTrue((self.data / "verified-accounts.json").exists())
        self.assertNotIn("short-lived-test-token", json.dumps(self.runner.result))

    def test_failed_discovery_job_is_not_a_successful_installation(self):
        self.runner.base_ready = Mock(return_value="base")
        self.kube.run.side_effect = [
            json.dumps({"metadata": {"labels": {"managed-by": "auto-discovery"}}, "spec": {}}),
            "job created",
            json.dumps({"status": {"conditions": [
                {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}]}}),
            "RDS AccessDenied"]
        with self.assertRaisesRegex(ValueError, "BackoffLimitExceeded"):
            self.runner.discovery_run()
        self.assertFalse(self.runner.result["resources"])

    def test_discovery_run_before_install_explains_what_to_do(self):
        self.runner.base_ready = Mock(return_value="base")
        self.kube.run.side_effect = [""]
        with self.assertRaisesRegex(ValueError, "아직 설치되지 않았습니다"):
            self.runner.discovery_run()
        self.assertIn("--ignore-not-found", self.kube.run.call_args.args[1])

    def test_ai_addon_refuses_a_harness_managed_runtime(self):
        arn = f"arn:aws:bedrock-agentcore:{self.runner.region}:{self.runner.account}:runtime/harness_x-abc"
        self.runner.request.update(harness_id=arn, operation_mode="report_only")
        self.runner.base_ready = Mock(return_value="base")
        control = self.clients["bedrock-agentcore-control"]
        control.get_agent_runtime.return_value = {"status": "READY"}
        control.get_paginator.return_value.paginate.return_value = [{"harnesses": [{"harnessId": "x-1"}]}]
        control.get_harness.return_value = {"harness": {"environment": {
            "agentCoreRuntimeEnvironment": {"agentRuntimeArn": arn}}}}
        with self.assertRaisesRegex(ValueError, "harness가 관리하는 Runtime"):
            self.runner.ai()
        self.assertFalse(self.runner.result["changes_started"])

    def test_target_account_requires_supported_role_name(self):
        draft = good_draft()
        draft["addons"] = {"auto-discovery": {"enabled": True, "image": "", "accounts": [{
            "account_id": "999999999999", "role_arn": "arn:aws:iam::999999999999:role/OtherRole",
            "regions": ["us-west-2"]}]}}
        self.assertTrue(any("DBMonitoringTargetRole" in e["message"] for e in server.configgen.shape_errors(draft)))

    def test_discovery_rejects_empty_or_unknown_engine_selection(self):
        for engines in ([], ["unknown"]):
            draft = good_draft()
            draft["addons"] = {"auto-discovery": {"enabled": True, "image": "", "enabled_engines": engines}}
            self.assertTrue(any("enabled_engines" in e["field"] for e in server.configgen.shape_errors(draft)))


if __name__ == "__main__":
    unittest.main()
