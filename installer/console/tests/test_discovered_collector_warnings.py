"""자동 발견 수집기가 DB 에 접속하지 못한 것은 배포를 실패로 만들지 않고 경고로 남는다 — 콘솔 쪽.

deploy.sh 의 수집 검증이 .generated/discovered-collector-warnings 에 경고 줄을 남기면 (test_pipeline_acceptance.py,
test_scrape_verification.py), 콘솔은 그것을 작업의 실행 결과에 "경고" 한 줄로 적는다:
  - 저장된 설정 적용 (operations.apply_config)
  - 기본 배포 마법사의 배포 작업 (server.act_deploy 의 완료 콜백)
마법사로 등록한 DB 의 수집기가 실패한 배포는 전과 같이 실패한다 (deploy.sh 가 0 이 아닌 코드로 끝난다 → 여기까지 오지 않는다).
"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_console import good_draft, server
import operations
from operations import Operations

POD_LINE = "⚠️ shop-closed: 자동 발견 수집기 mysql-exporter-shop-closed-7d9c의 정상·최신 mysql_up 없음 (배포 결과에는 넣지 않음)"
SCRAPE_LINE = "⚠️ 자동 발견 수집기가 DB 에 접속하지 못했습니다(배포 결과에는 넣지 않음): shop-pg-old"


def leave(repo, *lines):
    path = Path(repo) / ".generated" / "discovered-collector-warnings"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class WarningFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)

    def test_no_file_means_no_warning(self):
        self.assertEqual(operations.discovered_collector_warnings(self.repo), [])
        self.assertIsNone(operations.discovered_collector_note(self.repo))
        operations.clear_discovered_collector_warnings(self.repo)          # 없어도 조용히 지나간다

    def test_both_kinds_of_line_give_the_database_name_once(self):
        leave(self.repo, POD_LINE, SCRAPE_LINE, POD_LINE, "", "⚠️", SCRAPE_LINE.replace("shop-pg-old", "shop-closed"))
        self.assertEqual(operations.discovered_collector_warnings(self.repo), ["shop-closed", "shop-pg-old"])
        row, tail = operations.discovered_collector_note(self.repo)
        self.assertEqual(row, {"name": "자동 발견 수집기", "status": "warning", "detail": "DB 에 접속하지 못함: shop-closed, shop-pg-old"})
        self.assertEqual(tail, " · 자동 발견 수집기 2개는 DB에 접속하지 못함 (작업 로그의 ⚠️ 줄)")

    def test_the_lines_are_the_ones_the_verification_writes(self):
        """검증 쪽이 쓰는 두 문장이 바뀌면 여기서 이름을 뽑지 못한다: 실제 문장으로 확인한다."""
        deploy = (Path(operations.__file__).resolve().parents[2] / "deploy.sh").read_text(encoding="utf-8")
        scrape = (Path(operations.__file__).resolve().parents[2] / "scripts" / "verify-scrape-targets.py").read_text(encoding="utf-8")
        self.assertIn("자동 발견 수집기 ${exporter_pod}의 정상·최신 ${metric} 없음 (배포 결과에는 넣지 않음)", deploy)
        self.assertIn("⚠️ 자동 발견 수집기가 DB 에 접속하지 못했습니다(배포 결과에는 넣지 않음): {name}", scrape)

    def test_clearing_removes_only_that_file(self):
        path = leave(self.repo, POD_LINE)
        other = path.with_name("values.yaml")
        other.write_text("kept\n")
        operations.clear_discovered_collector_warnings(self.repo)
        self.assertFalse(path.exists())
        self.assertEqual(other.read_text(), "kept\n")


class AppliedConfigurationTests(unittest.TestCase):
    """저장된 설정 적용: 배포 스크립트가 성공으로 끝났을 때만 여기까지 온다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        session = Mock(region_name="us-west-2")
        clients = {}
        session.client.side_effect = lambda name, **kw: clients.setdefault(name, Mock())
        session.client("sts").get_caller_identity.return_value = {
            "Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/Installer/session"}
        self.config = {"project_name": "demo", "aws_account_id": "123456789012", "aws_region": "us-west-2",
                       "eks": {"cluster_name": "base"}}
        request = {"config": self.config, "addon": "network", "action": "apply", "config_file": "requested.yaml"}
        self.runner = Operations(session, self.data, self.data, request, Mock())
        self.runner.base_ready = Mock(return_value="base")

    def test_an_unreachable_discovered_collector_is_a_warning_on_a_successful_result(self):
        self.runner.command = Mock(side_effect=lambda *a, **k: leave(self.data, POD_LINE))       # 배포 스크립트가 남긴다
        self.runner.apply_config()
        self.assertEqual(self.runner.result["summary"],
                         "저장된 설정 적용 및 기본 수집 검증 완료 · 자동 발견 수집기 1개는 DB에 접속하지 못함 (작업 로그의 ⚠️ 줄)")
        self.assertEqual([(c["name"], c["status"]) for c in self.runner.result["checks"]],
                         [("배포 및 수집 검증", "passed"), ("자동 발견 수집기", "warning")])
        self.assertIn("shop-closed", self.runner.result["checks"][-1]["detail"])
        self.assertTrue((self.data / "applied-config.json").exists())                             # 적용은 기록된다

    def test_without_a_warning_the_result_is_what_it_was(self):
        self.runner.command = Mock()
        self.runner.apply_config()
        self.assertEqual(self.runner.result["summary"], "저장된 설정 적용 및 기본 수집 검증 완료")
        self.assertEqual([c["status"] for c in self.runner.result["checks"]], ["passed"])

    def test_a_warning_of_an_earlier_deployment_is_not_read_as_this_one(self):
        stale = leave(self.data, POD_LINE)
        seen = []
        self.runner.command = Mock(side_effect=lambda *a, **k: seen.append(stale.exists()))
        self.runner.apply_config()
        self.assertEqual(seen, [False])                                                           # 배포를 시작하기 전에 지웠다
        self.assertEqual([c["status"] for c in self.runner.result["checks"]], ["passed"])

    def test_a_failed_deployment_stays_a_failure_whatever_the_file_says(self):
        def failing(*a, **k):
            leave(self.data, POD_LINE)
            raise RuntimeError("설치 명령이 종료 코드 1로 실패했습니다. 위 로그의 오류를 확인하세요.")
        self.runner.command = Mock(side_effect=failing)
        with self.assertRaises(RuntimeError):
            self.runner.apply_config()
        self.assertFalse((self.data / "applied-config.json").exists())
        self.assertNotIn("warning", [c["status"] for c in self.runner.result["checks"]])

    def test_a_noted_line_is_a_warning_and_is_not_repeated(self):
        self.runner.noted("자동 발견 수집기", "DB 에 접속하지 못함: a")
        self.runner.noted("자동 발견 수집기", "DB 에 접속하지 못함: a")
        self.assertEqual(self.runner.result["checks"], [{"name": "자동 발견 수집기", "status": "warning", "detail": "DB 에 접속하지 못함: a"}])


class WizardDeployTests(unittest.TestCase):
    """기본 배포 마법사의 배포 작업은 배포 스크립트를 바로 돌린다: 완료 콜백이 같은 경고를 작업의 실행 결과로 남긴다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data, self.repo = Path(self.tmp.name) / "data", Path(self.tmp.name) / "repo"
        self.data.mkdir()
        self.repo.mkdir()
        # 설정을 만들 때 저장소의 예시 설정을 읽는다
        (self.repo / "config.example.yaml").write_text((server.REPO / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        self.jobs = Mock()
        self.jobs.running.return_value = None
        self.jobs.start.return_value = {"id": "20261205T000000Z-abcdef"}
        scope = patch.multiple(
            server, DATA=self.data, REPO=self.repo, DRAFT=self.data / "draft.json", CONFIG=self.data / "config.yaml",
            OWNED_EKS=self.data / "eks-created-by-console", DEPLOYED=self.data / "deployed.json", JOBS=self.jobs, PUBLIC=None)
        scope.start()
        self.addCleanup(scope.stop)
        self.d = good_draft()
        server.save_draft(self.d)

    def start(self, **body):
        with patch.object(server, "preflight", return_value=[]), patch.object(server, "eks_active", return_value=True), \
                patch.object(server, "assert_deployment_target"):
            server.act_deploy({"confirm": self.d["project_name"], **body})
        call = self.jobs.start.call_args
        return call.kwargs["on_exit"], call.kwargs["meta"]

    def view(self, meta, status="succeeded"):
        return server.job_view({"id": "20261205T000000Z-abcdef", "kind": "deploy", "status": status, "meta": meta})

    def test_a_successful_deployment_with_an_unreachable_discovered_collector_shows_the_warning(self):
        stale = leave(self.repo, SCRAPE_LINE)
        completed, meta = self.start()
        self.assertFalse(stale.exists())                           # 앞선 배포의 경고는 시작할 때 지운다
        self.assertNotIn("result", self.view(meta))                # 끝나기 전에는 실행 결과가 없다
        leave(self.repo, POD_LINE)                                 # 이번 배포의 수집 검증이 남겼다
        completed(0)
        result = self.view(meta)["result"]
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["summary"], "기본 배포 및 수집 검증 완료 · 자동 발견 수집기 1개는 DB에 접속하지 못함 (작업 로그의 ⚠️ 줄)")
        self.assertEqual(result["checks"], [{"name": "자동 발견 수집기", "status": "warning", "detail": "DB 에 접속하지 못함: shop-closed"}])
        self.assertTrue((self.data / "applied-config.json").exists())

    def test_a_successful_deployment_without_a_warning_has_the_page_it_had(self):
        completed, meta = self.start()
        completed(0)
        self.assertNotIn("result", self.view(meta))
        self.assertEqual(list((self.data / "results").glob("*.json")) if (self.data / "results").exists() else [], [])

    def test_a_failed_deployment_gets_no_result_and_no_applied_record(self):
        completed, meta = self.start()
        leave(self.repo, POD_LINE)
        completed(1)
        self.assertNotIn("result", self.view(meta, "failed"))
        self.assertFalse((self.data / "applied-config.json").exists())

    def test_a_dry_run_neither_clears_nor_reports(self):
        kept = leave(self.repo, POD_LINE)
        completed, meta = self.start(dry_run=True)
        completed(0)
        self.assertTrue(kept.exists())
        self.assertNotIn("result", self.view(meta))


if __name__ == "__main__":
    unittest.main()
