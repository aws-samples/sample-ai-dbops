"""오프라인 plan 에서 수동 AI 모델 점검이 보고서에 남는지 확인한다.

설치 트리 내장 시험과 같은 규칙만 쓴다(support 픽스처 + 제품 모듈 직접 import).
외부 호출은 전혀 하지 않는다 — OfflineRunner 는 모든 실행을 거부하고,
bedrock 관련 API 는 호출 경로 자체가 없다.
"""
import ast
import unittest

import support

from dbops_management import bedrock_access
from dbops_management.errors import DeployError
from dbops_management.preflight import FAIL, SKIP, WARN, Preflight
from dbops_management.process import OfflineRunner

LIB = support.INSTALL_ROOT / "scripts" / "lib" / "dbops_management"
MODEL_CHECK = "수동 AI 모델"
PROFILE_ARN = ("arn:aws:bedrock:" + support.BASE["region"] + ":" + support.BASE["account_id"]
               + ":inference-profile/apac.anthropic.claude-sonnet-4-20250514-v1:0")
DIRECT_ID = support.BASE["manual_ai"]["model_id"]


def disabled_config(allow_no_model=False):
    """manual_ai 비활성 설정 — diagnosis.targets 는 함께 비워야 설정 검증을 통과한다."""
    config = support.config(manual_ai={"enabled": False, "disabled_reason": "시연"}, diagnosis=None)
    if allow_no_model:
        config.values["allow_no_model"] = True
    return config


def model_checks(report):
    return [check for check in report.checks if check.name == MODEL_CHECK]


class OfflineBranchCallsModelUnconditionally(unittest.TestCase):
    """deploy.run 의 offline 분기가 조건 없이 preflight.model() 을 호출한다."""

    def setUp(self):
        self.run_function = next(
            node for node in ast.parse((LIB / "deploy.py").read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef) and node.name == "run"
        )
        self.offline_branch = next(
            node for node in ast.walk(self.run_function)
            if isinstance(node, ast.If) and ast.unparse(node.test) == "args.offline"
            and any("preflight.model()" in ast.unparse(stmt) for stmt in node.body)
        )

    def test_the_call_is_not_wrapped_in_a_condition(self):
        calls = [stmt for stmt in self.offline_branch.body
                 if isinstance(stmt, ast.Expr) and ast.unparse(stmt.value) == "preflight.model()"]
        self.assertEqual(len(calls), 1, ast.unparse(self.offline_branch))
        self.assertFalse([node for node in ast.walk(self.offline_branch)
                          if isinstance(node, ast.IfExp) and "preflight.model()" in ast.unparse(node)])

    def test_offline_branch_does_not_assign_verified_model_arns(self):
        assigned = [ast.unparse(target) for stmt in self.offline_branch.body
                    for node in ast.walk(stmt) if isinstance(node, ast.Assign)
                    for target in node.targets]
        self.assertNotIn("verified_model_arns", assigned)


class OfflineModelCheckIsReportedAsUnverified(unittest.TestCase):
    def test_a_profile_is_skipped_not_passed(self):
        preflight = Preflight(support.config(manual_ai={"enabled": True, "model_id": PROFILE_ARN}),
                              OfflineRunner(), offline=True)
        self.assertIsNone(preflight.model())
        self.assertIsNone(preflight.verified_model_arns)
        checks = model_checks(preflight.report)
        self.assertEqual([check.status for check in checks], [SKIP])

    def test_a_direct_model_is_skipped_not_passed(self):
        preflight = Preflight(support.config(manual_ai={"enabled": True, "model_id": DIRECT_ID}),
                              OfflineRunner(), offline=True)
        self.assertIsNone(preflight.model())
        self.assertEqual([check.status for check in model_checks(preflight.report)], [SKIP])

    def test_the_skip_says_the_cloud_was_not_checked(self):
        preflight = Preflight(support.config(manual_ai={"enabled": True, "model_id": PROFILE_ARN}),
                              OfflineRunner(), offline=True)
        preflight.model()
        detail = model_checks(preflight.report)[0].detail
        self.assertIn("오프라인", detail)
        self.assertNotIn("PASS", detail)


class DisabledModelReportIsUnchanged(unittest.TestCase):
    def test_disabled_without_the_flag_is_a_failure(self):
        preflight = Preflight(disabled_config(), OfflineRunner(), offline=True)
        preflight.model()
        self.assertEqual([check.status for check in model_checks(preflight.report)], [FAIL])

    def test_disabled_with_the_flag_is_a_warning(self):
        preflight = Preflight(disabled_config(allow_no_model=True), OfflineRunner(), offline=True)
        preflight.model()
        self.assertEqual([check.status for check in model_checks(preflight.report)], [WARN])


class UnverifiedProfileCannotBuildAPolicy(unittest.TestCase):
    def test_resolve_is_fail_closed_without_verified_arns(self):
        config = support.config(manual_ai={"enabled": True, "model_id": PROFILE_ARN})
        with self.assertRaises(DeployError) as caught:
            bedrock_access.resolve(config, None)
        self.assertEqual(caught.exception.code, "bedrock_profile_models_unresolved")


if __name__ == "__main__":
    unittest.main(verbosity=2)
