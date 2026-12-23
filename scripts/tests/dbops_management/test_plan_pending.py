"""plan --expect-pending 계약.

신규 설치 자동화(루트 훅)는 '아직 만들지 않은 값(DEFERRED/이미지)' 때문에 plan 이 20 으로
끝나는 것과 '사전점검 실패/설정 무효/모델 미선정' 을 구분해야 한다. --expect-pending 은
앞의 경우에만 exit 0 + ready_for_apply:false 를 주고, 뒤의 경우는 그대로 실패한다.
"""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import support

from dbops_management import deploy

SOURCE = support.SOURCE
#: 신규 설치(bootstrap) 경로에서만 허용되는 자리표시자.
DEFERRED_KEYS = {"eks_cluster_name": "DEFERRED", "amp_workspace_id": "DEFERRED",
                 "role_arn": "DEFERRED", "image": "DEFERRED"}


def bootstrap_document(**overrides):
    return support.document(bootstrap=True, **dict(DEFERRED_KEYS, **overrides))


def write_config(document):
    import yaml

    path = Path(tempfile.mkdtemp(prefix="dbops-plan-")) / "management.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return path


def plan(document, *extra):
    """offline plan 을 실행하고 (exit code, stdout) 을 돌려준다."""
    path = write_config(document)
    argv = [*extra, "--config", str(path), "--source", str(SOURCE),
            "--offline", "--out-dir", str(path.parent / "out")]
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = deploy.main(argv)
    return code, buffer.getvalue()


@unittest.skipUnless((SOURCE / "central-console" / "console.py").is_file(), "콘솔 소스가 스테이징되지 않음")
@unittest.skipUnless(support.HEALTH_STAGED, support.HEALTH_PENDING_REASON)
class ExpectPending(unittest.TestCase):
    def test_ready_plan_is_ok_without_the_flag(self):
        code, out = plan(support.document())
        self.assertEqual(code, 0, out)
        self.assertNotIn("ready_for_apply: false", out)

    def test_pending_values_fail_by_default(self):
        code, out = plan(bootstrap_document())
        self.assertEqual(code, 20, out)
        self.assertNotIn("ready_for_apply", out)

    def test_pending_values_pass_with_flag_but_are_not_complete(self):
        code, out = plan(bootstrap_document(), "plan", "--expect-pending")
        self.assertEqual(code, 0, out)
        self.assertIn("ready_for_apply: false", out)
        for key in DEFERRED_KEYS:
            self.assertIn("config:" + key, out)
        self.assertIn("'배포 완료' 가 아닙니다", out)

    def test_json_output_is_machine_readable(self):
        code, out = plan(bootstrap_document(), "plan", "--expect-pending", "--json")
        self.assertEqual(code, 0, out)
        document = json.loads(out[out.index("{"):out.rindex("}") + 1])
        self.assertFalse(document["ready_for_apply"])
        self.assertTrue(document["expect_pending"])
        self.assertEqual(sorted(document["pending"]),
                         sorted(["config:" + key for key in DEFERRED_KEYS] + ["image"]))

    def test_ready_plan_reports_ready_for_apply_true(self):
        code, out = plan(support.document(), "plan", "--expect-pending", "--json")
        self.assertEqual(code, 0, out)
        document = json.loads(out[out.index("{"):out.rindex("}") + 1])
        self.assertTrue(document["ready_for_apply"])
        self.assertEqual(document["pending"], [])
        self.assertNotIn("ready_for_apply: false", out)

    def test_preflight_failure_stays_failure(self):
        """모델 미선정(=오프라인 사전점검 FAIL)은 플래그가 있어도 20 이다."""
        document = bootstrap_document()
        document["manual_ai"] = {"enabled": False, "disabled_reason": "모델 미선정"}
        document["diagnosis"] = {"targets": []}  # 모델 없이 진단 대상만 두는 설정은 애초에 거부된다
        code, out = plan(document, "plan", "--expect-pending")
        self.assertEqual(code, 20, out)
        self.assertNotIn("ready_for_apply: false", out)

    def test_manual_ai_unconfigured_stays_incomplete(self):
        """의도적 비활성(--allow-no-model)도 완료가 아니라 60 이다."""
        document = bootstrap_document()
        document["manual_ai"] = {"enabled": False, "disabled_reason": "모델 미선정"}
        document["diagnosis"] = {"targets": []}  # 모델 없이 진단 대상만 두는 설정은 애초에 거부된다
        code, out = plan(document, "plan", "--expect-pending", "--allow-no-model")
        self.assertEqual(code, 60, out)
        self.assertNotIn("ready_for_apply: false", out)

    def test_invalid_config_stays_config_error(self):
        document = bootstrap_document()
        document["region"] = "seoul"
        code, out = plan(document, "plan", "--expect-pending")
        self.assertEqual(code, 30, out)

    def test_flag_is_rejected_outside_plan(self):
        for command in ("apply", "build-image", "render", "status", "diagnose-now"):
            with self.subTest(command=command):
                code, out = plan(support.document(), command, "--expect-pending")
                self.assertEqual(code, 30, out)


@unittest.skipUnless((SOURCE / "central-console" / "console.py").is_file(), "콘솔 소스가 스테이징되지 않음")
@unittest.skipIf(support.HEALTH_STAGED, "platform_health.py 가 도착해 차단이 해제됨")
class HealthModulePendingBlocksPlan(unittest.TestCase):
    """platform_health.py 도착 전 구간의 '의도된 차단' 을 증거로 남긴다.

    상태 화면 모듈이 번들 필수목록에 선언돼 있으므로 plan 은 AWS 를 건드리기 전에
    bundle_incomplete(exit 30)로 멈춘다. 이 상태는 '완료' 가 아니다.
    """

    def test_plan_fails_closed_with_bundle_incomplete(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code, out = plan(support.document())
        self.assertEqual(code, 30, out)
        # 사유는 stderr 로 나간다(표준출력의 plan 요약과 섞이지 않게)
        self.assertIn("bundle_incomplete", errors.getvalue())
        self.assertIn(support.HEALTH_REL, errors.getvalue())

    def test_expect_pending_flag_does_not_mask_the_block(self):
        code, out = plan(support.document(), "--expect-pending")
        self.assertEqual(code, 30, out)
        self.assertNotIn("RESULT: 완료", out)


class RootHookContract(unittest.TestCase):
    """루트 훅(lead 소유)과 래퍼/문서 레시피가 어긋나지 않는지 확인한다.

    훅은 preflight 를 'MANAGEMENT_OFFLINE=true MANAGEMENT_EXPECT_PENDING=true … plan' 으로
    호출한다. 래퍼가 이 환경변수를 plan 에서만 받아들이고, 문서도 같은 레시피를 적어야 한다.
    """

    hooks = [path / "scripts" / "lib" / "management-default.sh"
             for path in (SOURCE, support.PRODUCTION_SOURCE)]
    wrapper = support.WRAPPER
    readme = support.DOCS_DIR / "README_ko.md"

    def test_hook_requests_pending_only_plan(self):
        for hook in self.hooks:
            with self.subTest(hook=hook.parent.parent.parent.name):
                if not hook.is_file():
                    self.skipTest("루트 훅이 스테이징되지 않음")
                text = hook.read_text(encoding="utf-8")
                self.assertIn("MANAGEMENT_EXPECT_PENDING=true", text)
                for line in text.splitlines():
                    if "MANAGEMENT_EXPECT_PENDING=true" in line:
                        self.assertIn("MANAGEMENT_OFFLINE=true", line)
                        self.assertIn(" plan", line)
                self.assertNotIn("MANAGEMENT_EXPECT_PENDING=true bash \"${SCRIPT_DIR}/scripts/deploy-management.sh\" apply", text)

    def test_wrapper_and_docs_use_the_same_variable(self):
        wrapper = self.wrapper.read_text(encoding="utf-8")
        self.assertIn("MANAGEMENT_EXPECT_PENDING", wrapper)
        self.assertIn("--expect-pending", wrapper)
        self.assertIn('[ "${COMMAND}" = "plan" ]', wrapper)
        self.assertIn("MANAGEMENT_EXPECT_PENDING=true", self.readme.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
