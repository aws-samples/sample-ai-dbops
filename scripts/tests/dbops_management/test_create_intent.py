"""생성 의도(--build-image / --create-iam / --create-storageclass) 반영 계약.

플래그를 줬는데도 '아직 없음' 이 FAIL 이면 생성 단계에 도달하지 못한다(= 죽은 플래그).
반대로 모든 실패를 눌러버리면 '성공처럼 보이는 실패' 가 생긴다. 그래서 다음만 허용한다:
  - 리소스가 **없다** 는 응답 + 운영자가 명시한 생성 플래그 → WARN(생성 예정)
  - 권한 거부·시간초과·형식 오류 → 그대로 FAIL(fail closed)
"""
import contextlib
import io
import json
import unittest

import support

from dbops_management import deploy
from dbops_management.errors import DeployError
from dbops_management.preflight import EBS_CSI, FAIL, PASS, Preflight, WARN
import test_plan_pending as pending_tests

CLUSTER = {"identity": {"oidc": {"issuer": "https://oidc.eks.ap-northeast-2.amazonaws.com/id/ABCDEF"}}}


class Result:
    def __init__(self, out):
        self.code, self.out, self.err = 0, out, ""


class FakeRunner:
    """키워드가 errors 에 걸리면 그 DeployError 를 던지고, 아니면 responses 를 돌려준다."""

    def __init__(self, responses=None, errors=None):
        self.responses = responses or {}
        self.errors = errors or {}

    def available(self, tool):
        return True

    def run(self, argv, check=True):
        line = " ".join(argv)
        for keyword, exc in self.errors.items():
            if keyword in line:
                raise exc
        for keyword, out in self.responses.items():
            if keyword in line:
                return Result(out)
        raise DeployError("command_failed", line + " 실패 (exit 255)", "매핑되지 않은 호출")


NO_SUCH_ROLE = DeployError("command_failed", "aws iam get-role 실패 (exit 254)",
                           "An error occurred (NoSuchEntity) when calling the GetRole operation")
DENIED_ROLE = DeployError("command_failed", "aws iam get-role 실패 (exit 254)",
                          "An error occurred (AccessDenied) when calling the GetRole operation")
NO_SUCH_SC = DeployError("command_failed", "kubectl get storageclass gp3 실패 (exit 1)",
                         'Error from server (NotFound): storageclasses.storage.k8s.io "gp3" not found')
DENIED_SC = DeployError("command_failed", "kubectl get storageclass gp3 실패 (exit 1)",
                        'Error from server (Forbidden): storageclasses.storage.k8s.io is forbidden')
CSI_PRESENT = json.dumps({"items": [{"metadata": {"name": EBS_CSI}}]})
CSI_ABSENT = json.dumps({"items": []})


def statuses(report):
    return {check.name: check.status for check in report.checks}


class IamRole(unittest.TestCase):
    def check(self, exc, create_iam):
        flight = Preflight(support.config(), FakeRunner(errors={"iam get-role": exc}), create_iam=create_iam)
        flight.irsa(CLUSTER)
        return flight

    def test_missing_role_fails_without_the_flag(self):
        flight = self.check(NO_SUCH_ROLE, create_iam=False)
        self.assertEqual(statuses(flight.report)["IAM 역할 존재"], FAIL)

    def test_missing_role_is_planned_creation_with_the_flag(self):
        flight = self.check(NO_SUCH_ROLE, create_iam=True)
        self.assertEqual(statuses(flight.report)["IAM 역할 존재"], WARN)
        self.assertEqual(flight.report.failures, [])
        self.assertEqual(flight.will_create, ["IAM 역할 존재"])

    def test_access_denied_still_fails_with_the_flag(self):
        flight = self.check(DENIED_ROLE, create_iam=True)
        self.assertEqual(statuses(flight.report)["IAM 역할 존재"], FAIL)
        self.assertEqual(flight.will_create, [])


class StorageClass(unittest.TestCase):
    def check(self, exc, create_storageclass, csi=CSI_PRESENT):
        runner = FakeRunner(responses={"get csidrivers": csi}, errors={"get storageclass": exc})
        flight = Preflight(support.config(), runner, create_storageclass=create_storageclass)
        flight.storage()
        return flight

    def test_missing_storageclass_fails_without_the_flag(self):
        self.assertEqual(statuses(self.check(NO_SUCH_SC, False).report)["StorageClass 존재"], FAIL)

    def test_missing_storageclass_is_planned_creation_with_driver_present(self):
        flight = self.check(NO_SUCH_SC, True)
        self.assertEqual(statuses(flight.report)["StorageClass 존재"], WARN)
        self.assertEqual(statuses(flight.report)["CSI 드라이버 설치"], PASS)
        self.assertEqual(flight.report.failures, [])

    def test_planned_creation_without_csi_driver_fails(self):
        flight = self.check(NO_SUCH_SC, True, csi=CSI_ABSENT)
        self.assertEqual(statuses(flight.report)["CSI 드라이버 설치"], FAIL)

    def test_forbidden_still_fails_with_the_flag(self):
        self.assertEqual(statuses(self.check(DENIED_SC, True).report)["StorageClass 존재"], FAIL)


class BlockingDeferred(unittest.TestCase):
    class Args:
        def __init__(self, command, build_image=False):
            self.command, self.build_image = command, build_image

    def setUp(self):
        from dbops_management.config import load

        self.config = load(pending_tests.bootstrap_document())

    def blocking(self, command, build_image=False):
        return deploy.blocking_deferred(self.Args(command, build_image), self.config)

    def test_plan_is_never_blocked(self):
        self.assertEqual(self.blocking("plan"), [])

    def test_apply_needs_every_real_value(self):
        self.assertEqual(sorted(self.blocking("apply")),
                         ["amp_workspace_id", "eks_cluster_name", "image", "role_arn"])

    def test_apply_with_build_image_still_needs_cluster_amp_role(self):
        self.assertEqual(sorted(self.blocking("apply", build_image=True)),
                         ["amp_workspace_id", "eks_cluster_name", "role_arn"])

    def test_build_image_command_is_not_blocked_by_the_image_it_creates(self):
        """build-image 는 이미지를 만드는 명령이므로 image/클러스터/AMP/역할 DEFERRED 에 막히지 않는다."""
        self.assertEqual(self.blocking("build-image"), [])
        self.assertEqual(self.blocking("build-image", build_image=True), [])


@unittest.skipUnless((pending_tests.SOURCE / "central-console" / "console.py").is_file(), "콘솔 소스가 스테이징되지 않음")
@unittest.skipUnless(support.HEALTH_STAGED, support.HEALTH_PENDING_REASON)
class PlanWithBuildImage(unittest.TestCase):
    def test_image_to_be_built_is_not_pending(self):
        code, out = pending_tests.plan(support.document(image=""), "plan", "--build-image", "--json")
        self.assertEqual(code, 0, out)
        document = json.loads(out[out.index("{"):out.rindex("}") + 1])
        self.assertEqual(document["pending"], [])
        self.assertTrue(document["ready_for_apply"])
        self.assertIn("빌드·푸시할 예정", out)

    def test_image_without_build_flag_is_pending(self):
        code, out = pending_tests.plan(support.document(image=""), "plan", "--json")
        self.assertEqual(code, 20, out)
        document = json.loads(out[out.index("{"):out.rindex("}") + 1])
        self.assertEqual(document["pending"], ["image"])
        self.assertFalse(document["ready_for_apply"])


if __name__ == "__main__":
    unittest.main()
