"""추론 프로파일 IAM 권한 계약 시험(설치 트리 내장용).

이 파일은 설치기 트리의 다른 시험과 같은 규칙만 쓴다 — support 픽스처 + 제품 모듈 직접
import. 환경변수나 동적 적재가 없으므로 scripts/tests/dbops_management/ 에 그대로 둘 수 있다.

세 가지 잔여 결함만 닫는다(기능 확대 없음):
  1) 실재하지 않는 iam/console-policy.json·console-trust-policy.json 안내 6곳
  2) 기존 role_arn 만 쓰는 경로의 '정책 권한 미검증' 을 안내하지 않던 공백
  3) bedrock_provision.py 가 provision.ensure_role 을 60줄 복제하던 중복

실 IAM/Bedrock 호출은 하지 않는다(FakeRunner 전용). 기존 역할의 정책을 읽는 새 IAM 권한도
추가하지 않는다 — 읽지 않는다는 사실 자체를 사전점검이 WARN 으로 표시하게 했을 뿐이다.
"""
import json
import unittest

import support

from dbops_management import bedrock_access, provision
from dbops_management.errors import DeployError
from dbops_management.preflight import PASS, WARN, Preflight
from dbops_management.process import FakeRunner

EDITION_ROOT = support.INSTALL_ROOT
LIB = EDITION_ROOT / "scripts" / "lib" / "dbops_management"
ACCOUNT = support.BASE["account_id"]
REGION = support.BASE["region"]
FM_ID = support.BASE["manual_ai"]["model_id"]
FM_ARN = "arn:aws:bedrock:" + REGION + "::foundation-model/" + FM_ID
PROFILE_ID = "apac.anthropic.claude-sonnet-4-20250514-v1:0"
PROFILE_ARN = "arn:aws:bedrock:" + REGION + ":" + ACCOUNT + ":inference-profile/" + PROFILE_ID
DESTINATIONS = [
    "arn:aws:bedrock:ap-northeast-1::foundation-model/anthropic.claude-sonnet-4-20250514-v1:0",
    "arn:aws:bedrock:ap-northeast-2::foundation-model/anthropic.claude-sonnet-4-20250514-v1:0",
]
OIDC_HOST = support.OIDC_ISSUER.replace("https://", "")
PHANTOM = ("iam/console-policy.json", "iam/console-trust-policy.json")


def config(model_id=FM_ID):
    return support.config(manual_ai={"enabled": True, "model_id": model_id})


def bedrock_statements(policy):
    return [item for item in policy["Statement"]
            if any(str(action).startswith("bedrock:") for action in item.get("Action", []))]


class PhantomRemedyPaths(unittest.TestCase):
    """없는 파일을 가리키는 조치 안내가 남아 있으면 운영자가 막힌다."""

    def test_install_tree_has_no_iam_directory(self):
        self.assertFalse((EDITION_ROOT / "iam").exists())

    def test_no_source_points_at_missing_policy_files(self):
        targets = sorted(LIB.glob("*.py")) + [EDITION_ROOT / "manifests" / "console.yaml"]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for phantom in PHANTOM:
                with self.subTest(path=path.name, phantom=phantom):
                    self.assertNotIn(phantom, text)

    def test_role_missing_remedy_describes_manual_preparation(self):
        runner = FakeRunner({"aws iam get-role": (254, "", "An error occurred (NoSuchEntity) ...")})
        with self.assertRaises(DeployError) as caught:
            provision.ensure_role(runner, config(), OIDC_HOST, create=False)
        self.assertEqual(caught.exception.code, "role_missing")
        for phantom in PHANTOM:
            self.assertNotIn(phantom, caught.exception.remedy)
        self.assertIn("--create-iam", caught.exception.remedy)
        self.assertIn("확인하지 않습니다", caught.exception.remedy)
        self.assertEqual(len(runner.calls), 1)

    def test_preflight_remedies_have_no_phantom_paths(self):
        runner = FakeRunner({"aws iam get-role": (254, "", "An error occurred (AccessDenied) ...")})
        flight = Preflight(config(), runner, create_iam=False)
        flight.irsa({"identity": {"oidc": {"issuer": support.OIDC_ISSUER}}})
        for check in flight.report.checks:
            for phantom in PHANTOM:
                with self.subTest(check=check.name, phantom=phantom):
                    self.assertNotIn(phantom, (check.remedy or "") + check.detail)


class ExistingRolePolicyGap(unittest.TestCase):
    """--create-iam 없이 기존 역할을 쓰는 경로의 한계를 사전점검이 말하게 한다."""

    def flight(self, create_iam):
        runner = FakeRunner({"aws iam get-role": support.ROLE_JSON})
        flight = Preflight(config(), runner, create_iam=create_iam)
        flight.irsa({"identity": {"oidc": {"issuer": support.OIDC_ISSUER}}})
        return flight, runner

    def named(self, flight, name):
        return [check for check in flight.report.checks if check.name == name]

    def test_warns_that_the_existing_policy_was_not_verified(self):
        flight, runner = self.flight(create_iam=False)
        checks = self.named(flight, "기존 역할 권한")
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0].status, WARN)
        self.assertIn("확인하지 않았습니다", checks[0].detail)
        self.assertIn("보장되지 않습니다", checks[0].remedy)
        self.assertEqual(flight.report.failures, [])

    def test_no_extra_iam_api_call_is_made(self):
        flight, runner = self.flight(create_iam=False)
        self.assertEqual([call[:3] for call in runner.calls], [["aws", "iam", "get-role"]])

    def test_create_iam_path_does_not_show_the_warning(self):
        flight, runner = self.flight(create_iam=True)
        self.assertEqual(self.named(flight, "기존 역할 권한"), [])

    def test_trust_and_tag_checks_are_unchanged(self):
        flight, _ = self.flight(create_iam=False)
        statuses = {check.name: check.status for check in flight.report.checks}
        self.assertEqual(statuses["IRSA 신뢰관계"], PASS)
        self.assertEqual(statuses["IAM 역할 소유 태그"], PASS)


class DuplicationClosed(unittest.TestCase):
    """후보 모듈이 provision 을 복제하지 않고 파라미터로 붙는다."""

    def test_no_duplicate_provision_module(self):
        self.assertFalse((LIB / "bedrock_provision.py").exists())
        self.assertEqual(sorted(path.name for path in LIB.glob("bedrock_*.py")),
                         ["bedrock_access.py", "bedrock_preflight.py"])

    def test_single_definition_of_each_entry_point(self):
        for needle in ("def ensure_role(", "def permission_policy(", "def trust_policy("):
            hits = [path.name for path in LIB.glob("*.py")
                    if needle in path.read_text(encoding="utf-8")]
            with self.subTest(needle=needle):
                self.assertEqual(hits, ["provision.py"])

    def test_deploy_calls_the_single_provision_entry_point(self):
        text = (LIB / "deploy.py").read_text(encoding="utf-8")
        self.assertIn("provision.ensure_role(runner, config, cluster_oidc, create=True, model_access=model_access)", text)
        self.assertNotIn("bedrock_provision", text)


class PolicyContent(unittest.TestCase):
    def test_profile_grants_profile_and_destinations_with_condition(self):
        access = bedrock_access.resolve(config(PROFILE_ARN), DESTINATIONS)
        policy = provision.permission_policy(config(PROFILE_ARN), access)
        statements = {item["Sid"]: item for item in bedrock_statements(policy)}
        self.assertEqual(sorted(statements),
                         sorted([bedrock_access.SID_PROFILE, bedrock_access.SID_PROFILE_MODELS]))
        self.assertEqual(statements[bedrock_access.SID_PROFILE]["Resource"], [PROFILE_ARN])
        self.assertEqual(statements[bedrock_access.SID_PROFILE_MODELS]["Resource"], sorted(DESTINATIONS))
        self.assertEqual(statements[bedrock_access.SID_PROFILE_MODELS]["Condition"],
                         {"StringEquals": {"bedrock:InferenceProfileArn": PROFILE_ARN}})
        self.assertNotIn("*", json.dumps(bedrock_statements(policy)))

    def test_direct_model_keeps_identity_statement(self):
        policy = provision.permission_policy(config(FM_ARN), bedrock_access.resolve(config(FM_ARN)))
        statements = bedrock_statements(policy)
        self.assertEqual([item["Sid"] for item in statements], [bedrock_access.SID_DIRECT])
        self.assertEqual(statements[0]["Resource"], [FM_ARN])

    def test_amp_and_identity_statements_are_untouched(self):
        policy = provision.permission_policy(config(FM_ARN), bedrock_access.resolve(config(FM_ARN)))
        sids = [item.get("Sid") for item in policy["Statement"]]
        self.assertIn("AmpQueryOnly", sids)
        self.assertIn("WhoAmI", sids)

    def test_disabled_model_has_no_bedrock_statement(self):
        values = support.config(manual_ai={"enabled": False, "disabled_reason": "모델 미선정"},
                                diagnosis={"targets": []})
        self.assertEqual(bedrock_statements(provision.permission_policy(values, None)), [])

    def test_unresolved_profile_is_fail_closed(self):
        with self.assertRaises(DeployError) as caught:
            provision.permission_policy(config(PROFILE_ARN), None)
        self.assertEqual(caught.exception.code, "bedrock_profile_models_unresolved")

    def test_stale_verification_is_rejected(self):
        access = bedrock_access.resolve(config(PROFILE_ARN), DESTINATIONS)
        with self.assertRaises(DeployError) as caught:
            provision.permission_policy(config(FM_ARN), access)
        self.assertEqual(caught.exception.code, "bedrock_model_access_stale")


class PolicyBeforeWrite(unittest.TestCase):
    """권한 계산 실패 시 '정책 없는 역할' 을 남기지 않는다(외부 쓰기 0회)."""

    def test_unresolved_profile_stops_before_the_first_aws_call(self):
        runner = FakeRunner({})
        with self.assertRaises(DeployError) as caught:
            provision.ensure_role(runner, config(PROFILE_ARN), OIDC_HOST, create=True)
        self.assertEqual(caught.exception.code, "bedrock_profile_models_unresolved")
        self.assertEqual(runner.calls, [])

    def test_existing_role_is_updated_with_the_verified_policy(self):
        runner = FakeRunner({"aws iam get-role": support.ROLE_JSON, "aws iam put-role-policy": ""})
        access = bedrock_access.resolve(config(PROFILE_ARN), DESTINATIONS)
        arn, created = provision.ensure_role(runner, config(PROFILE_ARN), OIDC_HOST,
                                            create=True, model_access=access)
        self.assertFalse(created)
        self.assertEqual(arn, support.BASE["role_arn"])
        put = [call for call in runner.calls if call[:3] == ["aws", "iam", "put-role-policy"]]
        self.assertEqual(len(put), 1)
        document = json.loads(put[0][put[0].index("--policy-document") + 1])
        self.assertEqual(sorted(item["Sid"] for item in bedrock_statements(document)),
                         sorted([bedrock_access.SID_PROFILE, bedrock_access.SID_PROFILE_MODELS]))

    def test_role_creation_puts_the_policy_it_computed_first(self):
        created_json = json.dumps({"Role": {"Arn": support.BASE["role_arn"]}})
        runner = FakeRunner({
            "aws iam get-role": (254, "", "An error occurred (NoSuchEntity) ..."),
            "aws iam create-role": created_json,
            "aws iam put-role-policy": "",
        })
        access = bedrock_access.resolve(config(PROFILE_ARN), DESTINATIONS)
        arn, created = provision.ensure_role(runner, config(PROFILE_ARN), OIDC_HOST,
                                            create=True, model_access=access)
        self.assertTrue(created)
        verbs = [call[2] for call in runner.calls if call[:2] == ["aws", "iam"]]
        self.assertEqual(verbs, ["get-role", "create-role", "put-role-policy"])
        self.assertEqual([call for call in runner.calls if "invoke" in " ".join(call)], [])


if __name__ == "__main__":
    unittest.main()
