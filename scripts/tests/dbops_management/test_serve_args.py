"""컨테이너 기동 인자 조립 테스트(오프라인). 실제 콘솔을 실행하지 않는다.

serve 인자를 셸 문자열로 전개하지 않고 bootstrap.serve_argv 가 '값 단위' 로 만든다는 점이
핵심이다 — 그래서 켜짐/꺼짐 두 모드를 프로세스 없이 검증할 수 있다.
"""
from pathlib import Path
import tempfile
import unittest

import support  # noqa: F401  (sys.path 설정)

import bootstrap


def paths(tmp, with_diagnosis=True):
    state = Path(tmp)
    repo = state / "repo"
    (repo / "central-console").mkdir(parents=True, exist_ok=True)
    (repo / "central-console" / "console.py").write_text("", encoding="utf-8")
    private = state / "private"
    private.mkdir(parents=True, exist_ok=True)
    if with_diagnosis:
        (state / "diagnosis.json").write_text("{}", encoding="utf-8")
    return repo, private, state


def argv(env, with_diagnosis=True):
    with tempfile.TemporaryDirectory() as tmp:
        repo, private, state = paths(tmp, with_diagnosis)
        return bootstrap.serve_argv(env, repo, private, state, "/tls/tls.crt", "/tls/tls.key")


class IndependentApproval(unittest.TestCase):
    def test_default_has_no_strict_option(self):
        self.assertNotIn("--require-independent-approval", argv({"DBOPS_MANUAL_AI_ENABLED": "false"}))

    def test_explicit_true_enforces_without_live(self):
        result = argv({"DBOPS_MANUAL_AI_ENABLED": "false", "DBOPS_REQUIRE_INDEPENDENT_APPROVAL": "true"})
        self.assertIn("--require-independent-approval", result)
        self.assertNotIn("--enable-live", result)
        self.assertNotIn("--enable-live-writes", result)

    def test_explicit_false_preserves_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, private, state = paths(temporary)
            args = (repo, private, state, "/tls/tls.crt", "/tls/tls.key")
            plain = bootstrap.serve_argv({"DBOPS_MANUAL_AI_ENABLED": "false"}, *args)
            explicit = bootstrap.serve_argv({"DBOPS_MANUAL_AI_ENABLED": "false", "DBOPS_REQUIRE_INDEPENDENT_APPROVAL": "false"}, *args)
            self.assertEqual(plain, explicit)

    def test_typo_does_not_silently_disable_policy(self):
        for value in ("", "TRUE", "yes", "1"):
            with self.subTest(value=value), self.assertRaises(bootstrap.ServeConfigError):
                argv({"DBOPS_MANUAL_AI_ENABLED": "false", "DBOPS_REQUIRE_INDEPENDENT_APPROVAL": value})


class ManualAiEnabled(unittest.TestCase):
    def test_diagnosis_config_and_enable_live_present(self):
        result = argv({"DBOPS_MANUAL_AI_ENABLED": "true"})
        self.assertIn("--enable-live", result)
        self.assertIn("--diagnosis-config", result)
        # 백엔드가 읽는 경로는 상태 볼륨의 diagnosis.json 이다(sync-config 가 만든 파일)
        self.assertTrue(result[result.index("--diagnosis-config") + 1].endswith("diagnosis.json"))

    def test_never_enables_live_writes(self):
        for env in (
            {"DBOPS_MANUAL_AI_ENABLED": "true"},
            {"DBOPS_MANUAL_AI_ENABLED": "false"},
            {"DBOPS_MANUAL_AI_ENABLED": "true", "DBOPS_EXECUTION_REGION": "ap-northeast-2",
             "DBOPS_APPROVAL_TABLE": "aiops-approvals"},
        ):
            with self.subTest(env=env):
                self.assertNotIn("--enable-live-writes", argv(env))

    def test_missing_diagnosis_file_refused(self):
        with self.assertRaises(bootstrap.ServeConfigError):
            argv({"DBOPS_MANUAL_AI_ENABLED": "true"}, with_diagnosis=False)


class ManualAiDisabled(unittest.TestCase):
    def test_no_diagnosis_config_and_no_live(self):
        result = argv({"DBOPS_MANUAL_AI_ENABLED": "false"}, with_diagnosis=False)
        self.assertNotIn("--diagnosis-config", result)
        self.assertNotIn("--enable-live", result)
        self.assertIn("--tls-cert", result)
        self.assertEqual(result[result.index("--origin") + 1], "https://127.0.0.1:8765")


class ExecutionHistory(unittest.TestCase):
    def test_region_and_table_together(self):
        result = argv({
            "DBOPS_MANUAL_AI_ENABLED": "false",
            "DBOPS_EXECUTION_REGION": "ap-northeast-2",
            "DBOPS_APPROVAL_TABLE": "aiops-approvals",
            "DBOPS_JOURNAL_LOG_GROUP": "/aiops/action-executions",
        }, with_diagnosis=False)
        self.assertEqual(result[result.index("--execution-region") + 1], "ap-northeast-2")
        self.assertEqual(result[result.index("--approval-table") + 1], "aiops-approvals")
        self.assertEqual(result[result.index("--journal-log-group") + 1], "/aiops/action-executions")
        # server.py: --execution-region 은 --enable-live 를 요구한다
        self.assertIn("--enable-live", result)

    def test_region_without_table_refused(self):
        with self.assertRaises(bootstrap.ServeConfigError):
            argv({"DBOPS_MANUAL_AI_ENABLED": "false", "DBOPS_EXECUTION_REGION": "ap-northeast-2"},
                 with_diagnosis=False)

    def test_table_without_region_refused(self):
        with self.assertRaises(bootstrap.ServeConfigError):
            argv({"DBOPS_MANUAL_AI_ENABLED": "false", "DBOPS_APPROVAL_TABLE": "aiops-approvals"},
                 with_diagnosis=False)

    def test_absent_block_leaves_history_unconfigured(self):
        result = argv({"DBOPS_MANUAL_AI_ENABLED": "true"})
        self.assertNotIn("--execution-region", result)
        self.assertNotIn("--approval-table", result)


HEALTH = {
    "DBOPS_HEALTH_REGION": "ap-northeast-2",
    "DBOPS_HEALTH_WORKSPACE_ID": "ws-11112222-3333-4444-5555-666677778888",
    "DBOPS_HEALTH_CLUSTER_NAME": "dbops-workshop",
}


class PlatformHealth(unittest.TestCase):
    """EKS/Prometheus 상태 화면 배선. 세 값이 모두 있을 때만 켜고, 부분 설정은 거부한다."""

    def test_all_three_values_enable_health_and_live(self):
        result = argv(dict(HEALTH, DBOPS_MANUAL_AI_ENABLED="false"), with_diagnosis=False)
        self.assertEqual(result[result.index("--health-region") + 1], HEALTH["DBOPS_HEALTH_REGION"])
        self.assertEqual(result[result.index("--health-workspace-id") + 1], HEALTH["DBOPS_HEALTH_WORKSPACE_ID"])
        self.assertEqual(result[result.index("--health-cluster-name") + 1], HEALTH["DBOPS_HEALTH_CLUSTER_NAME"])
        # server.py: --health-* 도 --enable-live 를 요구한다
        self.assertIn("--enable-live", result)
        # 읽기 전용 경로다 — 쓰기 플래그는 어떤 조합에서도 붙지 않는다
        self.assertNotIn("--enable-live-writes", result)

    def test_health_works_without_manual_ai(self):
        """ui_only(manual AI false)에서도 상태 조회는 가능해야 한다."""
        result = argv(dict(HEALTH, DBOPS_MANUAL_AI_ENABLED="false"), with_diagnosis=False)
        self.assertNotIn("--diagnosis-config", result)
        self.assertIn("--health-region", result)

    def test_partial_configuration_refused(self):
        for omitted in sorted(HEALTH):
            env = {key: value for key, value in HEALTH.items() if key != omitted}
            env["DBOPS_MANUAL_AI_ENABLED"] = "false"
            with self.subTest(omitted=omitted):
                with self.assertRaises(bootstrap.ServeConfigError) as caught:
                    argv(env, with_diagnosis=False)
                self.assertIn(omitted, caught.exception.message)

    def test_blank_value_counts_as_absent_not_partial(self):
        env = dict(HEALTH, DBOPS_MANUAL_AI_ENABLED="false")
        env["DBOPS_HEALTH_CLUSTER_NAME"] = "   "
        with self.assertRaises(bootstrap.ServeConfigError):
            argv(env, with_diagnosis=False)

    def test_absent_block_leaves_health_unconfigured(self):
        result = argv({"DBOPS_MANUAL_AI_ENABLED": "false"}, with_diagnosis=False)
        for flag in ("--health-region", "--health-workspace-id", "--health-cluster-name"):
            self.assertNotIn(flag, result)
        self.assertNotIn("--enable-live", result)


if __name__ == "__main__":
    unittest.main()
