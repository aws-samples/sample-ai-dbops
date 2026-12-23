"""Installed inventory: current health, ownership scope, partial errors, and safe details."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from installations import Installations, pod_summary

REDIS_AUTH_SENTINEL = "never-return-this"     # 응답에 나오면 안 되는 가짜 Redis 암호


def aws_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "Read")


class InstalledResourcesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.data = self.repo / ".console"
        self.data.mkdir()
        (self.repo / ".generated" / "app-signals").mkdir(parents=True)
        self.session = Mock(region_name="ap-northeast-2")
        self.clients = {name: Mock() for name in ["sts", "eks", "amp", "grafana", "application-signals"]}
        self.session.client.side_effect = lambda name, **_: self.clients[name]
        self.clients["sts"].get_caller_identity.return_value = {
            "Account": "123456789012", "Arn": "arn:aws:iam::123456789012:role/installer"}
        self.eks = self.clients["eks"]
        self.eks.get_paginator.return_value.paginate.return_value = [{"clusters": ["mon"]}, {"clusters": ["apps"]}]
        self.eks.describe_cluster.side_effect = lambda name: {"cluster": {
            "name": name, "status": "ACTIVE", "version": "1.34", "resourcesVpcConfig": {"vpcId": "vpc-test"},
        }}
        self.eks.describe_addon.side_effect = lambda **kw: (
            {"addon": {"status": "ACTIVE", "addonVersion": "v1", "health": {"issues": []}}}
            if kw["clusterName"] == "apps" else self._missing())
        self.kube = Mock()
        self.kube.run.return_value = json.dumps({"items": [{"kind": "Pod", "metadata": {"name": "exporter"},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}]})
        self.kube.workloads.return_value = []
        self.jobs = Mock()
        self.jobs.list.return_value = [
            {"id": "20261113T000000Z-aaaaaa", "kind": "deploy", "status": "succeeded",
             "argv": ["bash", "deploy.sh"], "meta": {"project": "demo"}, "exit_code": 0},
            {"id": "20261113T000000Z-bbbbbb", "kind": "addon", "status": "succeeded",
             "argv": ["bash", "app-signals/deploy-app-signals.sh", "apps"], "exit_code": 0},
        ]
        self.record()

    @staticmethod
    def _missing():
        raise aws_error("ResourceNotFoundException")

    def record(self, account="123456789012"):
        (self.data / "deployed.json").write_text(json.dumps({
            "project_name": "demo", "aws_account_id": account, "aws_region": "ap-northeast-2",
            "cluster_name": "mon", "backend": "eks",
        }))
        (self.data / "config.yaml").write_text(yaml.safe_dump({
            "eks": {"cluster_name": "mon"}, "databases": {"redis": [
                {"name": "cache", "endpoint": "cache.example", "password": REDIS_AUTH_SENTINEL}]},
        }))
        (self.data / "eks-created-by-console").write_text(f"mon|ap-northeast-2|{account}")
        (self.repo / ".generated" / "app-signals" / "apps.addon").write_text(
            f"{account}|ap-northeast-2|amazon-cloudwatch-observability|demo")

    def reader(self):
        return Installations(self.session, self.repo, self.data, self.jobs, self.kube)

    def test_discovers_paginated_existing_clusters_and_links_owned_installation_history(self):
        result = self.reader().inventory()
        rows = {r["id"]: r for r in result["resources"]}
        self.assertEqual(set(rows), {"eks/mon", "eks/apps", "monitoring/mon", "app-signals/apps"})
        self.assertEqual(rows["eks/mon"]["source"], "console")
        self.assertEqual(rows["eks/apps"]["source"], "existing")
        self.assertEqual(rows["app-signals/apps"]["last_job"]["exit_code"], 0)
        self.assertEqual(rows["monitoring/mon"]["state"], "ready")
        self.assertNotIn(REDIS_AUTH_SENTINEL, json.dumps(result))
        self.assertTrue(result["checked_at"])

    def test_successful_install_does_not_hide_degraded_addon(self):
        self.eks.describe_addon.side_effect = None
        self.eks.describe_addon.return_value = {"addon": {"status": "DEGRADED", "health": {
            "issues": [{"code": "InsufficientNumberOfReplicas", "message": "Agent replica unavailable"}]}}}
        row = self.reader().signals_row("apps")
        self.assertEqual(row["state"], "degraded")
        self.assertEqual(row["last_job"]["status"], "succeeded")
        self.assertIn("Agent replica unavailable", row["issues"])

    def test_permissions_are_unknown_and_missing_marked_resource_is_not_healthy(self):
        self.eks.describe_addon.side_effect = aws_error("AccessDeniedException")
        self.assertEqual(self.reader().signals_row("apps")["state"], "unknown")
        self.eks.describe_addon.side_effect = aws_error("ResourceNotFoundException")
        self.assertEqual(self.reader().signals_row("apps")["state"], "missing")
        self.assertIsNone(self.reader().signals_row("mon"))

    def test_unowned_addon_is_discovered_without_adopting_it(self):
        (self.repo / ".generated" / "app-signals" / "apps.addon").unlink()
        row = self.reader().signals_row("apps")
        self.assertEqual(row["source"], "existing")
        self.assertIsNone(row["last_job"])

    def test_foreign_account_markers_are_ignored(self):
        self.record(account="999999999999")
        result = self.reader().inventory()
        self.assertNotIn("monitoring/mon", [r["id"] for r in result["resources"]])
        self.assertTrue(all(r["source"] == "existing" for r in result["resources"]))
        self.assertTrue(result["errors"])
        self.kube.run.assert_not_called()

    def test_list_denial_retains_known_resources_and_reports_partial_inventory(self):
        self.eks.get_paginator.return_value.paginate.side_effect = aws_error("AccessDeniedException")
        result = self.reader().inventory()
        self.assertTrue(result["errors"])
        self.assertIn("eks/mon", [r["id"] for r in result["resources"]])

    def test_workspace_error_keeps_other_results(self):
        (self.repo / ".generated" / "amp-workspace-id").write_text("ws-test")
        self.clients["amp"].describe_workspace.side_effect = aws_error("AccessDeniedException")
        rows = {r["id"]: r for r in self.reader().inventory()["resources"]}
        self.assertEqual(rows["amp/ws-test"]["state"], "unknown")
        self.assertEqual(rows["eks/mon"]["state"], "ready")

    def test_eks_installation_shows_its_amp_metrics_mirror(self):
        (self.repo / ".generated" / "amp-workspace-id").write_text("ws-mirror")
        (self.repo / ".generated" / "amp-mirror").write_text("ws-mirror")
        self.clients["amp"].describe_workspace.return_value = {"workspace": {"status": {"statusCode": "ACTIVE"}}}
        reader = self.reader()
        facts = {f["label"]: f["value"] for f in reader.monitoring_row()["facts"]}
        self.assertEqual((facts["지표 백엔드"], facts["AI용 AMP 지표 미러"]), ("EKS Prometheus·Grafana", "ws-mirror"))
        self.assertIn("amp/ws-mirror", [r["id"] for r in reader.inventory()["resources"]])
        (self.repo / ".generated" / "amp-mirror").unlink()
        self.assertNotIn("AI용 AMP 지표 미러", [f["label"] for f in self.reader().monitoring_row()["facts"]])

    def test_app_details_paginate_services_and_keep_lookup_failure_distinct_from_empty(self):
        self.kube.workloads.return_value = [
            {"name": "api", "namespace": "shop", "languages": ["python"], "ready": 1, "desired": 1},
            {"name": "unconfigured", "languages": []},
        ]
        client = self.clients["application-signals"]
        client.get_paginator.return_value.paginate.return_value = [
            {"ServiceSummaries": [{"KeyAttributes": {"Name": "api", "Environment": "eks:apps/shop"}}]},
            {"ServiceSummaries": [{"KeyAttributes": {"Name": "other", "Environment": "eks:other/shop"}}]},
        ]
        row = self.reader().detail("app-signals", "apps")
        self.assertEqual([r["name"] for r in row["workloads"]], ["api"])
        self.assertEqual([r["name"] for r in row["services"]], ["api"])
        client.get_paginator.return_value.paginate.side_effect = aws_error("AccessDeniedException")
        row = self.reader().detail("app-signals", "apps")
        self.assertIn("services_error", row)
        self.assertEqual(row["state"], "ready", "addon state and service lookup must remain independent")

    def test_dryrun_cannot_replace_actual_install_history(self):
        self.jobs.list.return_value.insert(0, {
            "id": "20261113T000001Z-cccccc", "kind": "addon", "status": "succeeded",
            "argv": ["bash", "app-signals/deploy-app-signals.sh", "--dry-run", "apps"],
        })
        self.assertEqual(self.reader().signals_row("apps")["last_job"]["id"], "20261113T000000Z-bbbbbb")

    def test_cleanup_history_is_attached_to_each_recorded_cluster(self):
        self.jobs.list.return_value.insert(0, {
            "id": "cleanup", "kind": "addon", "status": "succeeded",
            "meta": {"addon": "app-signals", "action": "cleanup", "project": "demo",
                     "clusters": ["apps", "mon"]}})
        reader = self.reader()
        self.assertEqual(reader.latest_job("app-signals", "apps")["id"], "cleanup")
        self.assertEqual(reader.latest_job("app-signals", "mon")["id"], "cleanup")
        self.assertIsNone(reader.latest_job("app-signals", "unrelated"))

    def test_legacy_cleanup_history_is_scoped_to_current_installation(self):
        self.jobs.list.return_value.insert(0, {
            "id": "cleanup", "kind": "addon", "status": "succeeded",
            "meta": {"addon": "app-signals", "action": "cleanup", "project": "demo"}})
        reader = self.reader()
        self.assertEqual(reader.latest_job("app-signals", "mon")["id"], "cleanup")
        self.assertEqual(reader.latest_job("app-signals", "apps")["id"], "20261113T000000Z-bbbbbb")

    def test_detail_rejects_invalid_or_untracked_targets(self):
        for kind, name in [("eks", "../other"), ("monitoring", "other"), ("amp", "ws-untracked"), ("delete", "mon")]:
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.reader().detail(kind, name)

    def test_controller_replica_deficit_is_not_hidden_by_one_ready_pod(self):
        items = [
            {"kind": "Deployment", "metadata": {"name": "exporter"}, "spec": {"replicas": 2},
             "status": {"readyReplicas": 1}},
            {"kind": "Pod", "metadata": {"name": "exporter-1"},
             "status": {"conditions": [{"type": "Ready", "status": "True"}]}},
            {"kind": "Pod", "metadata": {"name": "old-job", "ownerReferences": [{"kind": "Job"}]},
             "status": {"phase": "Failed"}},
        ]
        summary = pod_summary(items)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["state"], "degraded")
        self.assertEqual(pod_summary([])["state"], "missing")

    def test_pods_that_were_just_created_are_starting_not_broken(self):
        """설치 직후 몇 분은 수집기가 뜨는 중이다. 그동안을 '문제 있음' 으로 보여 주지 않는다 (실습 환경에서 두 번 모두 보였다)."""
        from datetime import datetime, timezone
        at = datetime(2026, 12, 4, 6, 0, 0, tzinfo=timezone.utc)
        ready = {"kind": "Pod", "metadata": {"name": "grafana-1", "creationTimestamp": "2026-12-04T05:00:00Z"},
                 "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}
        fresh = {"kind": "Pod", "metadata": {"name": "exporter-1", "creationTimestamp": "2026-12-04T05:58:00Z"},
                 "status": {"phase": "Pending", "containerStatuses": [{"restartCount": 0, "state": {"waiting": {"reason": "ContainerCreating"}}}]}}
        self.assertEqual(pod_summary([ready, fresh], at)["state"], "pending")
        # 같은 Pod 라도 오래됐으면 문제다
        old = {**fresh, "metadata": {"name": "exporter-1", "creationTimestamp": "2026-12-04T05:40:00Z"}}
        self.assertEqual(pod_summary([ready, old], at)["state"], "degraded")
        # 방금 만든 Pod 라도 실패를 되풀이하고 있으면 문제다
        for status in ({"phase": "Pending", "containerStatuses": [{"restartCount": 0, "state": {"waiting": {"reason": "ImagePullBackOff"}}}]},
                       {"phase": "Running", "containerStatuses": [{"restartCount": 4, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}]},
                       {"phase": "Failed"}):
            with self.subTest(status=status):
                self.assertEqual(pod_summary([ready, {**fresh, "status": status}], at)["state"], "degraded")
        # 시각을 읽을 수 없으면 시작하는 중으로 보지 않는다
        self.assertEqual(pod_summary([ready, {**fresh, "metadata": {"name": "exporter-1"}}], at)["state"], "degraded")
        # 컨트롤러가 새 Pod 를 올리는 중 (방금 바꾼 설치): Pod 가 아직 보이지 않아도 진행 중이다
        rolling = {"kind": "Deployment", "metadata": {"name": "exporter", "creationTimestamp": "2026-12-01T00:00:00Z"},
                   "spec": {"replicas": 2}, "status": {"readyReplicas": 1, "conditions": [
                       {"type": "Progressing", "status": "True", "reason": "ReplicaSetUpdated"}]}}
        summary = pod_summary([ready, rolling], at)
        self.assertEqual(summary["state"], "pending")
        self.assertEqual(summary["controllers"], [{"name": "exporter", "kind": "Deployment", "desired": 2, "ready": 1}])
        stalled = {**rolling, "status": {"readyReplicas": 1, "conditions": [
            {"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}]}}
        self.assertEqual(pod_summary([ready, stalled], at)["state"], "degraded")
        done = {**rolling, "status": {"readyReplicas": 1, "conditions": [
            {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}]}}
        self.assertEqual(pod_summary([ready, done], at)["state"], "degraded")          # 다 올렸는데 모자란다
        self.assertEqual(pod_summary([ready], at)["state"], "ready")

    def test_controllers_without_pods_keep_the_states_they_had(self):
        """검토에서 나온 것 (2026-12-04): Pod 가 하나도 없을 때의 상태가 "시작하는 중" 을 넣으면서 달라졌다."""
        from datetime import datetime, timezone
        at = datetime(2026, 12, 4, 6, 0, 0, tzinfo=timezone.utc)

        def deployment(replicas, ready, created="2026-12-01T00:00:00Z"):
            return {"kind": "Deployment", "metadata": {"name": "exporter", "creationTimestamp": created},
                    "spec": {"replicas": replicas}, "status": {"readyReplicas": ready, "conditions": [
                        {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}]}}

        # 모든 컨트롤러를 0 으로 줄여 둔 설치: 중지됨 (Pod 가 없다고 "없음" 이 아니다)
        self.assertEqual(pod_summary([deployment(0, 0), deployment(0, 0)], at)["state"], "stopped")
        # 오래된 컨트롤러가 Pod 를 하나도 만들지 못한다 (할당량 · 승인 거부 등): 문제다
        self.assertEqual(pod_summary([deployment(1, 0)], at)["state"], "degraded")
        # 방금 만든 컨트롤러는 Pod 가 아직 없어도 시작하는 중이다
        self.assertEqual(pod_summary([deployment(1, 0, created="2026-12-04T05:58:00Z")], at)["state"], "pending")
        # 아무것도 없다
        self.assertEqual(pod_summary([], at)["state"], "missing")
        # 준비된 Pod 가 남아 있어도 컨트롤러를 모두 0 으로 줄였으면 중지됨 (전과 같다)
        ready = {"kind": "Pod", "metadata": {"name": "grafana-1", "creationTimestamp": "2026-12-04T05:00:00Z"},
                 "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}
        self.assertEqual(pod_summary([ready, deployment(0, 0)], at)["state"], "stopped")

    @patch("installations.addons.status", return_value={
        "custom-metrics": {"state": "pending", "detail": "수집기가 시작하는 중: mysql-exporter"}, "central-sync": {"state": "on"},
        "network": {"state": "verified"}, "auto-discovery": {"state": "off"},
        "multi-account": {"state": "off"}, "ai-agent": {"state": "off"}, "app-signals": {"state": "off"}})
    def test_an_addon_that_is_starting_counts_as_installed(self, status):
        """수집기를 올리는 동안 커스텀 메트릭이 '미설치' 로 보이면 안 된다 (검토에서 나온 것, 2026-12-04)."""
        row = self.reader().list()["installations"][0]
        metrics = next(a for a in row["addons"] if a["id"] == "custom-metrics")
        self.assertEqual(metrics["state"], "pending")
        self.assertTrue(metrics["installed"])

    def test_a_deployment_that_is_rolling_out_is_reported_as_starting(self):
        import addons
        base = {"spec": {"replicas": 1}, "status": {"readyReplicas": 0}}
        self.assertTrue(addons.rolling_out({**base, "status": {"conditions": [
            {"type": "Available", "status": "False"}, {"type": "Progressing", "status": "True", "reason": "NewReplicaSetCreated"}]}}))
        self.assertFalse(addons.rolling_out({**base, "status": {"conditions": [
            {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}]}}))
        self.assertFalse(addons.rolling_out({**base, "status": {"conditions": [
            {"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}]}}))
        self.assertFalse(addons.rolling_out(base))
        self.assertFalse(addons.rolling_out({}))

    @patch("installations.addons.status", return_value={
        "custom-metrics": {"state": "on"}, "central-sync": {"state": "on"},
        "network": {"state": "verified"}, "auto-discovery": {"state": "on"},
        "multi-account": {"state": "off"}, "ai-agent": {"state": "off"},
        "app-signals": {"state": "on", "detail": "apps: ACTIVE"}})
    def test_one_installation_groups_base_and_does_not_borrow_another_clusters_addon(self, status):
        data = self.reader().list()
        self.assertEqual(len(data["installations"]), 1)
        row = data["installations"][0]
        self.assertEqual(row["id"], "installation/mon")
        self.assertEqual({r["kind"] for r in row["components"]}, {"eks", "monitoring"})
        signals = next(a for a in row["addons"] if a["id"] == "app-signals")
        self.assertFalse(signals["installed"], "the installed addon on apps must not appear on mon")
        self.assertTrue(all(a["cluster"] == "mon" for a in row["addons"]))
        self.assertNotIn(REDIS_AUTH_SENTINEL, json.dumps(data))
        self.eks.get_paginator.assert_not_called()

    @patch("installations.addons.status", return_value={})
    def test_same_cluster_addon_is_nested_with_actual_version(self, status):
        self.eks.describe_addon.side_effect = None
        self.eks.describe_addon.return_value = {"addon": {"status": "ACTIVE", "addonVersion": "v7"}}
        row = self.reader().list()["installations"][0]
        signals = next(a for a in row["addons"] if a["id"] == "app-signals")
        self.assertTrue(signals["installed"])
        self.assertEqual(signals["version"], "v7")
        self.assertEqual(signals["cluster"], "mon")

    @patch("installations.addons.status", return_value={})
    def test_addon_query_failure_is_not_reported_as_uninstalled_or_healthy(self, status):
        self.eks.describe_addon.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "DescribeAddon")
        row = self.reader().list()["installations"][0]
        signals = next(a for a in row["addons"] if a["id"] == "app-signals")
        self.assertIsNone(signals["installed"])
        self.assertEqual(signals["state"], "unknown")
        self.assertEqual(row["state"], "unknown")

    def test_no_installation_record_does_not_turn_existing_clusters_into_deployments(self):
        (self.data / "deployed.json").unlink()
        self.assertEqual(self.reader().list()["installations"], [])
        self.kube.run.assert_not_called()

    def test_group_detail_rejects_foreign_cluster(self):
        with self.assertRaisesRegex(ValueError, "배포 기록"):
            self.reader().detail("installation", "apps")

    @patch("installations.addons.status", return_value={})
    def test_installed_details_use_successfully_applied_config_not_unapplied_draft(self, status):
        cfg = {"project_name": "demo", "aws_account_id": "123456789012", "aws_region": "ap-northeast-2",
               "eks": {"cluster_name": "mon"}, "databases": {"redis": [{"name": "applied-cache"}]}}
        (self.data / "applied-config.json").write_text(json.dumps({"config": cfg}))
        self.assertEqual(self.reader().list()["installations"][0]["databases"][0]["name"], "applied-cache")
