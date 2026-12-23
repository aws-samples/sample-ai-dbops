"""Acceptance regressions for rejected requests, deployment state and recovery."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from botocore.exceptions import ClientError

from test_console import good_draft, server, configgen
import addons
from jobs import Jobs

# 테스트용 가짜 값 (실제 자격 증명 아님)
FAKE_ADMIN_PW = "test-password"
NAME_UNDER_ENV = "example-env/postgresql/monitor"
NAME_SAME_PREFIX_ONLY = "example-env-other/monitor"
NAME_ELSEWHERE = "db-monitoring/example/monitor"


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.jobs = Mock()
        self.jobs.running.return_value = None
        self.jobs.start.return_value = {"id": "20261112T000000Z-abcdef"}
        self.scope = patch.multiple(
            server, DATA=self.data, DRAFT=self.data / "draft.json",
            CONFIG=self.data / "config.yaml", OWNED_EKS=self.data / "eks-created-by-console",
            DEPLOYED=self.data / "deployed.json", JOBS=self.jobs, PUBLIC=None,
        )
        self.scope.start()
        self.addCleanup(self.scope.stop)
        self.d = good_draft()
        server.save_draft(self.d)
        self.handler = object.__new__(server.Handler)

    def post(self, path, body):
        return self.handler._route("POST", path, {}, body)

    def test_wrong_confirmation_preserves_existing_config(self):
        server.CONFIG.write_text("running-job-config\n")
        with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=False):
            for action in (server.act_deploy, server.act_cleanup):
                with self.subTest(action=action.__name__):
                    with self.assertRaises(ValueError):
                        action({"confirm": "wrong"})
                    self.assertEqual(server.CONFIG.read_text(), "running-job-config\n")
        self.jobs.start.assert_not_called()

    def test_running_job_rejects_draft_change(self):
        original = server.DRAFT.read_bytes()
        self.jobs.running.return_value = "20261112T000000Z-111111"
        modified = copy.deepcopy(self.d)
        modified["monitoring"]["default_grade"] = "bronze"
        with self.assertRaises(RuntimeError):
            self.post("/api/draft", {"draft": modified})
        self.assertEqual(server.DRAFT.read_bytes(), original)

    def test_conflicting_deploy_cannot_change_config_or_ownership(self):
        self.jobs.running.return_value = "20261112T000000Z-111111"
        self.jobs.start.side_effect = RuntimeError("busy")
        server.CONFIG.write_text("running-job-config\n")
        server.OWNED_EKS.write_text("original-owner\n")
        server.DEPLOYED.write_text("original-deployment\n")
        before = {p: p.read_bytes() for p in (server.CONFIG, server.OWNED_EKS, server.DEPLOYED)}
        with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=False):
            with self.assertRaises(RuntimeError):
                self.post("/api/deploy", {"confirm": self.d["project_name"]})
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_cleanup_failure_keeps_cluster_ownership(self):
        marker = f"{self.d['eks']['cluster_name']}|{self.d['aws_region']}|{self.d['aws_account_id']}\n"
        server.OWNED_EKS.write_text(marker)
        server.act_cleanup({"confirm": self.d["project_name"], "delete_eks": True})
        callback = self.jobs.start.call_args.kwargs["on_exit"]
        callback(1)
        self.assertTrue(server.OWNED_EKS.exists(), "failed cleanup lost ownership marker")
        self.assertEqual(server.OWNED_EKS.read_text(), marker)

    def test_deployed_target_change_is_rejected_before_saving(self):
        server.write_config(self.d)
        server.DEPLOYED.write_text(json.dumps({k: self.d[k] for k in
                                              ("project_name", "aws_region", "aws_account_id")}))
        before = server.DRAFT.read_bytes()
        for field in ("project_name", "cluster_name", "backend"):
            modified = copy.deepcopy(self.d)
            if field == "project_name":
                modified[field] = "another-project"
            elif field == "cluster_name":
                modified["eks"][field] = "another-cluster"
            else:
                modified["backend"]["type"] = "managed"
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    self.post("/api/draft", {"draft": modified})
                self.assertEqual(server.DRAFT.read_bytes(), before)

    def test_unknown_addon_settings_are_rejected(self):
        before = server.DRAFT.read_bytes()
        with self.assertRaises(ValueError):
            self.post("/api/addons/unknown-addon/settings", {"enabled": True})
        self.assertEqual(server.DRAFT.read_bytes(), before)

    def test_monitoring_user_rejects_out_of_range_port(self):
        with self.assertRaises(ValueError):
            server.act_monitoring_user({
                "engine": "aurora-mysql", "host": "db.example", "port": 70000,
                "admin_user": "admin", "monitor_user": "monitor", "admin_password": FAKE_ADMIN_PW,
            })
        self.jobs.start.assert_not_called()

    def test_monitoring_user_rejects_a_secret_name_under_the_console_environment(self):
        """통합 콘솔 호스트는 <환경 이름>/ 아래의 비밀을 읽지 못한다: 그 이름으로는 만들지 않는다."""
        body = {"engine": "aurora-postgresql", "host": "db.example", "admin_user": "admin", "monitor_user": "monitor",
                "admin_password": FAKE_ADMIN_PW}
        with patch.dict(server.os.environ, {"ENV_NAME": "example-env"}):
            with self.assertRaises(ValueError) as refused:
                server.act_monitoring_user({**body, "secret_name": NAME_UNDER_ENV})
            self.assertIn("example-env/", str(refused.exception))
            self.jobs.start.assert_not_called()
            server.act_monitoring_user({**body, "secret_name": NAME_SAME_PREFIX_ONLY})      # 접두사만 같은 이름은 된다
            server.act_monitoring_user({**body, "secret_name": NAME_ELSEWHERE})
        self.assertEqual(self.jobs.start.call_count, 2)
        with patch.dict(server.os.environ, clear=False) as env:                              # 단독 설치 콘솔: 검사하지 않는다
            env.pop("ENV_NAME", None)
            server.act_monitoring_user({**body, "secret_name": NAME_UNDER_ENV})
        self.assertEqual(self.jobs.start.call_count, 3)

    def test_malformed_draft_does_not_replace_saved_draft(self):
        before = server.DRAFT.read_bytes()
        for key, value in (("databases", "bad"), ("dynamodb", "false"), ("addons", [])):
            with self.subTest(field=key):
                with self.assertRaises(ValueError):
                    self.post("/api/draft", {"draft": {**self.d, key: value}})
                self.assertEqual(server.DRAFT.read_bytes(), before)

    def test_launch_failure_restores_ownership(self):
        self.jobs.start.side_effect = RuntimeError("cannot launch")
        with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=False):
            with self.assertRaises(RuntimeError):
                server.act_deploy({"confirm": self.d["project_name"]})
        self.assertFalse(server.OWNED_EKS.exists())
        self.assertFalse(server.DEPLOYED.exists())

    def applied(self, **change):
        """끝난 기본 설치의 적용 기록 (배포·설정 적용이 성공했을 때 남는 파일)."""
        config = {k: self.d[k] for k in ("project_name", "aws_region", "aws_account_id")}
        config["eks"] = {"cluster_name": self.d["eks"]["cluster_name"]}
        config.update(change)
        (self.data / "applied-config.json").write_text(json.dumps({"config": config}))

    def test_wizard_apply_on_installed_base_runs_saved_settings_operation(self):
        self.applied()
        record = {k: self.d[k] for k in ("project_name", "aws_region", "aws_account_id")}
        record.update(cluster_name=self.d["eks"]["cluster_name"], backend="eks", marker="unchanged")
        server.DEPLOYED.write_text(json.dumps(record))
        before = server.DEPLOYED.read_bytes()
        with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=True), \
                patch.object(server, "start_operation", return_value={"id": "20261112T000000Z-abcdef"}) as operation:
            job = server.act_deploy({"confirm": self.d["project_name"], "apply": True})
        self.assertEqual(job["id"], "20261112T000000Z-abcdef")
        operation.assert_called_once()
        self.assertEqual(operation.call_args.args[:2], ("base-config", "apply"))
        # 전체 배포 작업은 시작하지 않고, 배포 기록도 다시 쓰지 않는다
        self.jobs.start.assert_not_called()
        self.assertEqual(server.DEPLOYED.read_bytes(), before)

    def test_wizard_apply_without_finished_base_install_is_rejected(self):
        cases = {"no record": None, "other project": {"project_name": "other"},
                 "other cluster": {"eks": {"cluster_name": "other-eks"}}}
        for name, change in cases.items():
            with self.subTest(case=name):
                (self.data / "applied-config.json").unlink(missing_ok=True)
                if change is not None:
                    self.applied(**change)
                with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=True), \
                        patch.object(server, "start_operation") as operation:
                    with self.assertRaisesRegex(ValueError, "기본 설치가 없습니다"):
                        server.act_deploy({"confirm": self.d["project_name"], "apply": True})
                operation.assert_not_called()
        self.jobs.start.assert_not_called()

    def test_wizard_apply_requires_active_cluster_confirmation_and_passing_preflight(self):
        self.applied()
        with patch.object(server, "start_operation") as operation:
            with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=False):
                with self.assertRaisesRegex(ValueError, "기본 설치가 없습니다"):
                    server.act_deploy({"confirm": self.d["project_name"], "apply": True})
            with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=True):
                with self.assertRaises(ValueError):
                    server.act_deploy({"confirm": "wrong", "apply": True})
                with self.assertRaisesRegex(ValueError, "dry-run"):
                    server.act_deploy({"dry_run": True, "apply": True})
                with self.assertRaisesRegex(ValueError, "true 또는 false"):
                    server.act_deploy({"confirm": self.d["project_name"], "apply": "true"})
            blocked = [{"severity": "error", "message": "이미 생성된 EKS의 노드 설정은 바꿀 수 없습니다"}]
            with patch.object(server, "preflight", return_value=blocked), patch.object(server, "eks_active", return_value=True):
                with self.assertRaisesRegex(ValueError, "배포 전 확인 실패"):
                    server.act_deploy({"confirm": self.d["project_name"], "apply": True})
        operation.assert_not_called()

    def test_base_installed_needs_matching_record_and_active_cluster(self):
        self.assertFalse(server.base_installed(self.d, True))
        self.applied()
        self.assertTrue(server.base_installed(self.d, True))
        self.assertFalse(server.base_installed(self.d, False))
        with patch.object(server, "eks_active", side_effect=ValueError("EKS 클러스터 상태가 CREATING입니다")):
            self.assertFalse(server.base_installed(self.d))
        renamed = copy.deepcopy(self.d)
        renamed["eks"]["cluster_name"] = "another-eks"
        self.assertFalse(server.base_installed(renamed, True))

    def test_string_destructive_flags_are_rejected(self):
        for field in ("dry_run", "delete_eks", "keep_data"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                server.act_cleanup({"confirm": self.d["project_name"], field: "false"})
        self.jobs.start.assert_not_called()

    def test_eks_permission_failure_is_not_a_missing_cluster(self):
        session = Mock()
        session.client.return_value.describe_cluster.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "DescribeCluster")
        with patch.object(server, "session", return_value=session), self.assertRaises(ClientError):
            server.eks_active(self.d)

    def test_eks_in_transition_is_not_a_new_cluster(self):
        session = Mock()
        session.client.return_value.describe_cluster.return_value = {"cluster": {"status": "CREATING"}}
        with patch.object(server, "session", return_value=session), self.assertRaises(ValueError):
            server.eks_active(self.d)

    def test_create_rejects_unavailable_options_without_starting_job(self):
        choices = {"versions": [{"version": "1.37"}], "instance_types": [],
                   "availability_zones": ["us-west-2a", "us-west-2b"]}
        with patch.object(server, "eks_active", return_value=False), patch.object(server, "session"), \
                patch.object(server.inventory, "eks_options", return_value=choices):
            with self.assertRaisesRegex(ValueError, "노드 인스턴스"):
                server.act_deploy({"confirm": self.d["project_name"]})
        self.jobs.start.assert_not_called()
        self.assertFalse(server.OWNED_EKS.exists())

    def test_aws_option_lookup_error_blocks_creation(self):
        error = ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "DescribeInstanceTypes")
        with patch.object(server, "eks_active", return_value=False), patch.object(server, "session"), \
                patch.object(server.inventory, "eks_options", side_effect=error):
            with self.assertRaisesRegex(ValueError, "선택 목록|생성 옵션"):
                server.act_deploy({"confirm": self.d["project_name"]})
        self.jobs.start.assert_not_called()

    def test_invalid_node_size_is_rejected_before_aws_lookup_or_job(self):
        self.d["eks"]["node_count"] = 2.9
        server.save_draft(self.d)
        with patch.object(server, "session") as session:
            with self.assertRaisesRegex(ValueError, "정수"):
                server.act_deploy({"confirm": self.d["project_name"]})
        session.assert_not_called()
        self.jobs.start.assert_not_called()

    def test_changed_owned_cluster_options_cannot_be_reported_as_applied(self):
        server.OWNED_EKS.write_text(
            f"{self.d['eks']['cluster_name']}|{self.d['aws_region']}|{self.d['aws_account_id']}")
        session, kube = Mock(), Mock()
        kube.run.return_value = ""
        session.client.return_value.describe_cluster.return_value = {"cluster": {
            "version": "1.36", "resourcesVpcConfig": {
                "vpcId": self.d["eks"]["vpc_id"], "subnetIds": self.d["eks"]["subnet_ids"]}}}
        session.client.return_value.describe_nodegroup.return_value = {"nodegroup": {
            "instanceTypes": [self.d["eks"]["node_instance_type"]],
            "scalingConfig": {"desiredSize": 3, "minSize": 2, "maxSize": 5}}}
        with patch.object(server, "eks_active", return_value=True), \
                patch.object(server, "session", return_value=session), patch.object(server, "kube", return_value=kube):
            with self.assertRaisesRegex(ValueError, "이미 생성된"):
                server.act_deploy({"confirm": self.d["project_name"]})
        self.jobs.start.assert_not_called()

    def test_existing_monitoring_cannot_be_adopted_by_another_console(self):
        self.d["eks"]["mode"] = "existing"
        kube = Mock()
        kube.run.return_value = "db-monitoring"
        with patch.object(server, "kube", return_value=kube):
            issues = server.preflight(self.d)
        self.assertTrue(any(i["severity"] == "error" and "배포 기록" in i["message"] for i in issues))


class InputAcceptanceTests(unittest.TestCase):
    def test_duplicate_subnets_rejected(self):
        d = good_draft()
        d["eks"]["subnet_ids"] = ["subnet-a", "subnet-a"]
        self.assertIn("eks.subnet_ids", {e["field"] for e in configgen.validate(d)})

    def test_invalid_replica_count_returns_field_error(self):
        d = good_draft()
        d["monitoring"]["default_replicas"] = "not-a-number"
        self.assertIn("monitoring.default_replicas", {e["field"] for e in configgen.validate(d)})

    def test_string_boolean_is_not_silently_enabled(self):
        d = good_draft()
        d["network"]["create_vpc_peering"] = "false"
        self.assertIn("network.create_vpc_peering", {e["field"] for e in configgen.validate(d)})


class AddonAcceptanceTests(unittest.TestCase):
    def test_job_stays_busy_until_completion_records_are_committed(self):
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        def completed(code):
            entered.set()
            release.wait(5)
            done.set()
        with tempfile.TemporaryDirectory() as repo:
            jobs = Jobs(repo, repo)
            job = jobs.start("test", "test", ["/bin/sh", "-c", "exit 0"], on_exit=completed)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(jobs.running(), job["id"])
                self.assertEqual(jobs.get(job["id"])["status"], "running")
                with self.assertRaises(RuntimeError):
                    jobs.start("test", "collision", ["/bin/sh", "-c", "exit 0"])
            finally:
                release.set()
                done.wait(3)
                # Join the pump before removing its state directory.
                import time
                for _ in range(100):
                    if not jobs.running():
                        break
                    time.sleep(.01)
            self.assertEqual(jobs.get(job["id"])["status"], "succeeded")

    def test_eks_backend_central_sync_is_detected_without_amp(self):
        session = Mock(region_name="us-west-2")
        session.client.return_value.get_function.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "absent"}}, "GetFunction")
        kube = Mock()
        cfg = {"aws_region": "us-west-2", "backend": {"type": "eks"},
               "eks": {"cluster_name": "test-eks"}}
        with tempfile.TemporaryDirectory() as repo, patch.object(
            addons, "_gen", side_effect=lambda repo, name: "installed" if name == "grafana-eks" else None
        ):
            result = addons.status(session, repo, cfg, kube)
        self.assertEqual(result["central-sync"]["state"], "on")
        kube.run.assert_called_once()

    def test_shared_config_apply_is_latest_for_all_config_cards(self):
        session = Mock(region_name="us-west-2")
        session.client.return_value.get_function.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "absent"}}, "GetFunction")
        jobs = [
            {"id": "latest-apply", "kind": "addon", "status": "succeeded",
             "meta": {"addon": "auto-discovery", "action": "apply", "project": "demo"},
             "result": {"summary": "설정 적용 완료"}},
            {"id": "older-deploy", "kind": "deploy", "status": "succeeded", "meta": {"project": "demo"}},
        ]
        with tempfile.TemporaryDirectory() as repo:
            result = addons.status(session, repo, {"project_name": "demo"},
                                   data_dir=repo, jobs=jobs)
        for card in ("custom-metrics", "network", "auto-discovery"):
            self.assertEqual(result[card]["last_job"]["id"], "latest-apply")
            self.assertEqual(result[card]["last_job"]["result"]["summary"], "설정 적용 완료")

    def test_wizard_apply_is_latest_for_all_config_cards(self):
        session = Mock(region_name="us-west-2")
        session.client.return_value.get_function.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "absent"}}, "GetFunction")
        jobs = [
            {"id": "wizard-apply", "kind": "addon", "status": "succeeded",
             "meta": {"addon": "base-config", "action": "apply", "project": "demo"},
             "result": {"summary": "저장된 설정 적용 및 기본 수집 검증 완료"}},
            {"id": "older-deploy", "kind": "deploy", "status": "succeeded", "meta": {"project": "demo"}},
        ]
        with tempfile.TemporaryDirectory() as repo:
            result = addons.status(session, repo, {"project_name": "demo"}, data_dir=repo, jobs=jobs)
        for card in ("custom-metrics", "network", "auto-discovery"):
            self.assertEqual(result[card]["last_job"]["id"], "wizard-apply")
        # 다른 프로젝트의 변경 적용은 이 설치의 카드에 붙지 않는다
        jobs[0]["meta"]["project"] = "other"
        with tempfile.TemporaryDirectory() as repo:
            result = addons.status(session, repo, {"project_name": "demo"}, data_dir=repo, jobs=jobs)
        self.assertEqual(result["network"]["last_job"]["id"], "older-deploy")

    def test_disappeared_recovered_process_is_not_running_forever(self):
        with tempfile.TemporaryDirectory() as repo:
            jobs = Jobs(repo, repo)
            jid = "20261112T000000Z-abcdef"
            jobs._write({"id": jid, "status": "running", "pgid": 987654321})
            jobs.current = (jid, None, 987654321)
            with patch("jobs.alive", return_value=False):
                self.assertIsNone(jobs.running())
            self.assertEqual(jobs.get(jid)["status"], "interrupted")
