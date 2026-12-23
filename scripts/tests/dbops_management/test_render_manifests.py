"""매니페스트 렌더링: 토큰 치환, 보안 속성, 진단 설정 flat 계약."""
import json
import unittest

import support
import yaml
from dbops_management import bundle as bundle_module
from dbops_management import render
from dbops_management.errors import DeployError

MANIFEST = support.MANIFEST_DIR / "console.yaml"


class FakeBundle:
    hash = "b" * 64
    entries = [("central-console/console.py", "c" * 64)]

    def __init__(self, with_backend=True):
        self.with_backend = with_backend

    def has(self, relative):
        return self.with_backend and relative == bundle_module.DIAGNOSIS_REL


def rendered(config, with_backend=True):
    bundle = FakeBundle(with_backend)
    image = config["image"]
    diagnosis = render.diagnosis_json(config) if config.manual_ai_enabled else ""
    metadata = render.deploy_metadata_json(config, bundle, image)
    documents = [item for item in yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")) if item]
    mapping = render.tokens(config, image, bundle.hash, "deadbeef", diagnosis, metadata)
    return render.render_documents(documents, mapping, str(MANIFEST)), diagnosis, metadata


def by_kind(documents, kind):
    return next(item for item in documents if item["kind"] == kind)


def container_env(documents):
    container = by_kind(documents, "Deployment")["spec"]["template"]["spec"]["containers"][0]
    return {item["name"]: item.get("value") for item in container["env"]}


class TokenSubstitution(unittest.TestCase):
    def test_no_tokens_remain_and_values_match_config(self):
        config = support.config()
        documents, _, _ = rendered(config)
        text = yaml.safe_dump_all(documents)
        self.assertNotIn("RENDER_", text)
        self.assertEqual(by_kind(documents, "ServiceAccount")["metadata"]["annotations"]["eks.amazonaws.com/role-arn"], config["role_arn"])
        self.assertEqual(by_kind(documents, "Deployment")["spec"]["template"]["spec"]["containers"][0]["image"], config["image"])

    def test_unknown_token_is_refused(self):
        with self.assertRaises(DeployError) as caught:
            render.substitute({"a": "RENDER_NOPE"}, {})
        self.assertEqual(caught.exception.code, "unknown_token")

    def test_leftover_token_is_refused(self):
        with self.assertRaises(DeployError) as caught:
            render.assert_no_tokens({"a": ["RENDER_LEFT"]}, "test")
        self.assertEqual(caught.exception.code, "token_left")

    def test_substitution_is_whole_string_only(self):
        self.assertEqual(render.substitute({"a": "prefix RENDER_NAMESPACE"}, {"RENDER_NAMESPACE": "x"}), {"a": "prefix RENDER_NAMESPACE"})


class SecurityProperties(unittest.TestCase):
    def setUp(self):
        self.documents, _, _ = rendered(support.config())

    def test_no_public_exposure(self):
        kinds = {item["kind"] for item in self.documents}
        self.assertNotIn("Ingress", kinds)
        self.assertEqual(by_kind(self.documents, "Service")["spec"]["type"], "ClusterIP")

    def test_pod_security_hardening(self):
        pod = by_kind(self.documents, "Deployment")["spec"]["template"]["spec"]
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod["securityContext"]["runAsUser"], 10001)
        self.assertEqual(pod["securityContext"]["fsGroup"], 10001)
        container = pod["containers"][0]
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        mounts = {item["mountPath"] for item in container["volumeMounts"]}
        self.assertEqual(mounts, {"/state", "/config", "/tls", "/tmp"})

    def test_tls_secret_is_group_readable_for_fsgroup(self):
        volumes = {item["name"]: item for item in by_kind(self.documents, "Deployment")["spec"]["template"]["spec"]["volumes"]}
        # Secret 볼륨은 root:fsGroup 소유로 마운트된다 → 0400 이면 비루트 컨테이너가 읽을 수 없다
        self.assertEqual(volumes["tls"]["secret"]["defaultMode"], 0o440)

    def test_probes_are_tcp_because_origin_is_pinned(self):
        container = by_kind(self.documents, "Deployment")["spec"]["template"]["spec"]["containers"][0]
        for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
            self.assertIn("tcpSocket", container[probe], probe)

    def test_single_replica_recreate_strategy(self):
        deployment = by_kind(self.documents, "Deployment")["spec"]
        self.assertEqual(deployment["replicas"], 1)
        self.assertEqual(deployment["strategy"]["type"], "Recreate")

    def test_state_pvc_is_retained(self):
        pvc = by_kind(self.documents, "PersistentVolumeClaim")
        self.assertEqual(pvc["metadata"]["labels"]["dbops.aws/retain"], "true")
        self.assertEqual(pvc["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")


class DiagnosisDocument(unittest.TestCase):
    def test_flat_keys_only(self):
        config = support.config(diagnosis={
            "targets": [{"id": "workshop-pg", "engine": "postgresql", "labels": {"db_instance": "workshop-pg"}}],
            "freshness_seconds": 300,
        })
        document = render.diagnosis_document(config)
        self.assertEqual(
            sorted(document),
            ["account_id", "amp_workspace_id", "freshness_seconds", "label_allowlist", "model_id",
             "region", "schema_version", "targets", "verify_account"],
        )
        self.assertEqual(document["model_id"], config["manual_ai"]["model_id"])
        self.assertEqual(document["amp_workspace_id"], config["amp_workspace_id"])
        self.assertEqual(document["schema_version"], 1)
        # 사용자가 준 값은 유지하고, 주지 않은 기본값만 명시적으로 기록한다
        self.assertEqual(document["freshness_seconds"], 300)
        self.assertIs(document["verify_account"], True)
        self.assertEqual(document["label_allowlist"], {"db_instance": ["workshop-pg"]})
        self.assertEqual(document["targets"], [
            {"id": "workshop-pg", "engine": "postgresql", "labels": {"db_instance": "workshop-pg"}},
        ])

    def test_defaults_written_explicitly(self):
        document = render.diagnosis_document(support.config())
        self.assertEqual(document["freshness_seconds"], 120)
        self.assertIs(document["verify_account"], True)
        for forbidden in ("amp", "model", "managed_by", "manual_ai_enabled", "query_url"):
            self.assertNotIn(forbidden, document)

    def test_disabled_model_has_no_diagnosis_document(self):
        config = support.config(manual_ai={"enabled": False, "disabled_reason": "모델 선정 전"}, diagnosis={})
        with self.assertRaises(DeployError) as caught:
            render.diagnosis_document(config)
        self.assertEqual(caught.exception.code, "diagnosis_disabled")

    def test_deploy_metadata_reports_missing_backend(self):
        config = support.config()
        metadata = json.loads(render.deploy_metadata_json(config, FakeBundle(with_backend=False), config["image"]))
        self.assertFalse(metadata["diagnosis_backend_present"])
        self.assertEqual(metadata["diagnosis_backend_path"], bundle_module.DIAGNOSIS_REL)


class PlatformHealthEnv(unittest.TestCase):
    """상태 화면 env 는 검증된 설정값에서만 나온다(새 값을 만들지 않는다)."""

    HEALTH_KEYS = ("DBOPS_HEALTH_REGION", "DBOPS_HEALTH_WORKSPACE_ID", "DBOPS_HEALTH_CLUSTER_NAME")

    def test_env_matches_config_exactly(self):
        config = support.config()
        documents, _, _ = rendered(config)
        env = container_env(documents)
        self.assertEqual(env["DBOPS_HEALTH_REGION"], config["region"])
        self.assertEqual(env["DBOPS_HEALTH_WORKSPACE_ID"], config["amp_workspace_id"])
        self.assertEqual(env["DBOPS_HEALTH_CLUSTER_NAME"], config["eks_cluster_name"])

    def test_deferred_cluster_name_renders_empty_without_touching_other_tokens(self):
        from dbops_management.config import DEFERRED

        config = support.config(eks_cluster_name=DEFERRED, bootstrap=True)
        documents, _, _ = rendered(config)
        env = container_env(documents)
        self.assertEqual(env["DBOPS_HEALTH_CLUSTER_NAME"], "")
        # 기존 설치 경로의 토큰은 그대로 유지된다(자리표시자 검증과 충돌 금지)
        self.assertEqual(env["AWS_REGION"], config["region"])
        self.assertEqual(env["DBOPS_HEALTH_REGION"], config["region"])
        self.assertEqual(env["DBOPS_HEALTH_WORKSPACE_ID"], config["amp_workspace_id"])

    def test_health_env_present_even_when_manual_ai_disabled(self):
        config = support.config(manual_ai={"enabled": False, "disabled_reason": "모델 선정 전"}, diagnosis={})
        documents, _, _ = rendered(config)
        env = container_env(documents)
        self.assertEqual(env["DBOPS_MANUAL_AI_ENABLED"], "false")
        for key in self.HEALTH_KEYS:
            self.assertTrue(env[key], key)

    def test_health_tokens_do_not_leak_placeholder_text(self):
        config = support.config()
        documents, _, _ = rendered(config)
        text = yaml.safe_dump_all(documents)
        self.assertNotIn("RENDER_", text)
        self.assertNotIn("DEFERRED", container_env(documents)["DBOPS_HEALTH_CLUSTER_NAME"])


if __name__ == "__main__":
    unittest.main()
