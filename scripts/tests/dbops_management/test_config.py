"""설정 검증: 명시 전용 입력, 진단 백엔드 계약(flat 키), 신규 설치 DEFERRED 경로."""
import unittest

import support
from dbops_management.config import load
from dbops_management.errors import DeployError


class RequiredInputs(unittest.TestCase):
    def test_accepts_fully_specified_document(self):
        config = support.config()
        self.assertEqual(config["namespace"], {"workshop": "observability", "production": "db-monitoring"}[support.EDITION])
        self.assertEqual(config.amp_workspace_arn, "arn:aws:aps:ap-northeast-2:111122223333:workspace/ws-11111111-2222-3333-4444-555555555555")
        self.assertEqual(config.cluster_arn, "arn:aws:eks:ap-northeast-2:111122223333:cluster/dbops-" + support.EDITION)
        self.assertEqual(config.source_dir_name, support.EDITION)

    def test_missing_required_keys_fail_with_names(self):
        for key in ("account_id", "region", "eks_cluster_name", "amp_workspace_id", "storage_class"):
            with self.subTest(key=key):
                document = support.document()
                document[key] = ""
                with self.assertRaises(DeployError) as caught:
                    load(document)
                self.assertEqual(caught.exception.code, "missing_required")
                self.assertIn(key, caught.exception.message)

    def test_namespace_must_match_edition_unless_explicit(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(namespace="default"))
        self.assertEqual(caught.exception.code, "namespace_mismatch")
        allowed = load(support.document(namespace="default", allow_foreign_namespace=True))
        self.assertEqual(allowed["namespace"], "default")

    def test_tag_image_reference_refused(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(image="111122223333.dkr.ecr.ap-northeast-2.amazonaws.com/dbops-console:latest"))
        self.assertEqual(caught.exception.code, "invalid_image")

    def test_role_account_must_match(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(role_arn="arn:aws:iam::999988887777:role/dbops-console-irsa"))
        self.assertEqual(caught.exception.code, "role_account_mismatch")

    def test_ownership_tags_required(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(ownership_tags={"dbops.aws/component": "management-console"}))
        self.assertEqual(caught.exception.code, "missing_ownership_tags")


class ManualAiGate(unittest.TestCase):
    def test_model_id_required_when_enabled(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(manual_ai={"enabled": True, "model_id": ""}))
        self.assertEqual(caught.exception.code, "missing_model_id")

    def test_disabled_requires_reason(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(manual_ai={"enabled": False}, diagnosis={}))
        self.assertEqual(caught.exception.code, "missing_disabled_reason")
        config = load(support.document(manual_ai={"enabled": False, "disabled_reason": "모델 선정 전"}, diagnosis={}))
        self.assertFalse(config.manual_ai_enabled)

    def test_manual_ai_block_must_be_explicit(self):
        document = support.document()
        document.pop("manual_ai")
        with self.assertRaises(DeployError) as caught:
            load(document)
        self.assertEqual(caught.exception.code, "missing_manual_ai")


class DiagnosisContract(unittest.TestCase):
    """진단 백엔드(diagnosis.py)가 받는 flat 키 계약을 배포 입력 단계에서 강제한다."""

    def test_unknown_keys_refused(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={"targets": [{"id": "a", "engine": "mysql", "labels": {"db_instance": "a"}}], "managed_by": "x"}))
        self.assertEqual(caught.exception.code, "diagnosis_unknown_keys")

    def test_nested_amp_or_model_refused(self):
        for key in ("amp", "model", "manual_ai_enabled"):
            with self.subTest(key=key):
                document = support.document()
                document["diagnosis"][key] = {"anything": 1}
                with self.assertRaises(DeployError) as caught:
                    load(document)
                self.assertEqual(caught.exception.code, "diagnosis_unknown_keys")

    def test_optional_knobs_allowed(self):
        config = load(support.document(diagnosis={
            "schema_version": 1,
            "targets": [{"id": "shop-mysql", "engine": "mysql", "labels": {"db_instance": "shop-mysql"}}],
            "freshness_seconds": 300,
            "max_tokens": 2000,
            "label_allowlist": {"db_instance": ["shop-mysql"]},
        }))
        self.assertEqual(config["diagnosis"]["schema_version"], 1)

    def test_schema_version_must_be_one(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={"schema_version": 2, "targets": [{"id": "a", "engine": "mysql", "labels": {"db_instance": "a"}}]}))
        self.assertEqual(caught.exception.code, "diagnosis_schema_version")

    def test_targets_required_when_model_present(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={}))
        self.assertEqual(caught.exception.code, "diagnosis_targets_required")

    def test_engine_and_labels_validated(self):
        cases = [
            ({"id": "a", "engine": "cassandra", "labels": {"db_instance": "a"}}, "diagnosis_target_engine"),
            ({"id": "a", "engine": "mysql", "labels": {}}, "diagnosis_target_labels"),
            ({"id": "a", "engine": "mysql", "labels": {"cluster": "a"}}, "diagnosis_target_label_unknown"),
            ({"id": "a", "engine": "dynamodb", "labels": {"db_instance": "a"}}, "diagnosis_target_label_missing"),
            ({"id": "a", "engine": "mysql", "labels": {"db_instance": 7}}, "diagnosis_target_label_types"),
            ({"id": "a", "engine": "mysql", "labels": {"db_identifier": "a"}}, "diagnosis_target_db_identifier"),
            ({"id": "a", "engine": "mysql", "labels": {"db_instance": "a", "pod": "p-1"}}, "diagnosis_target_replica_label"),
            ({"id": "a", "engine": "mysql", "labels": {"db_instance": 'a"} or up{'}}, "diagnosis_target_label_value"),
            ({"id": "a", "engine": "mysql", "labels": {"db_instance": "a", "table_name": "t"}}, "diagnosis_target_label_forbidden"),
            ({"id": "a", "engine": "mysql", "labels": {"db_instance": "a", "region": "us-east-1"}}, "diagnosis_target_label_conflict"),
            ({"engine": "mysql", "labels": {"db_instance": "a"}}, "diagnosis_target_id"),
            ({"id": "a b", "engine": "mysql", "labels": {"db_instance": "a"}}, "diagnosis_target_id"),
            ({"id": "a", "engine": "mysql", "labels": {"db_instance": "a"}, "note": "x"}, "diagnosis_target_unknown_keys"),
        ]
        for target, code in cases:
            with self.subTest(target=target):
                with self.assertRaises(DeployError) as caught:
                    load(support.document(diagnosis={"targets": [target]}))
                self.assertEqual(caught.exception.code, code)

    def test_duplicate_target_id_refused(self):
        target = {"id": "same", "engine": "mysql", "labels": {"db_instance": "a"}}
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={"targets": [target, dict(target)]}))
        self.assertEqual(caught.exception.code, "diagnosis_target_id_duplicate")

    def test_dynamodb_target_uses_table_name(self):
        config = load(support.document(diagnosis={"targets": [{"id": "orders", "engine": "dynamodb", "labels": {"table_name": "orders"}}]}))
        self.assertEqual(config["diagnosis"]["targets"][0]["labels"]["table_name"], "orders")

    def test_label_allowlist_must_be_mapping_and_cover_targets(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={
                "targets": [{"id": "a", "engine": "mysql", "labels": {"db_instance": "a"}}],
                "label_allowlist": ["db_instance"],
            }))
        self.assertEqual(caught.exception.code, "diagnosis_allowlist_invalid")
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={
                "targets": [{"id": "a", "engine": "mysql", "labels": {"db_instance": "a"}}],
                "label_allowlist": {"db_instance": ["other"]},
            }))
        self.assertEqual(caught.exception.code, "diagnosis_allowlist_missing")
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={
                "targets": [{"id": "a", "engine": "mysql", "labels": {"db_instance": "a"}}],
                "label_allowlist": {"pod": ["p-1"]},
            }))
        self.assertEqual(caught.exception.code, "diagnosis_allowlist_label")

    def test_knob_ranges_match_backend(self):
        for key, value, code in (
            ("freshness_seconds", 0, "diagnosis_knob_number"),
            ("max_tokens", 10, "diagnosis_knob_range"),
            ("verify_account", "yes", "diagnosis_knob_bool"),
        ):
            with self.subTest(key=key):
                document = support.document()
                document["diagnosis"][key] = value
                with self.assertRaises(DeployError) as caught:
                    load(document)
                self.assertEqual(caught.exception.code, code)

    def test_allowlist_derived_from_targets(self):
        from dbops_management.config import diagnosis_label_allowlist

        config = load(support.document(diagnosis={"targets": [
            {"id": "pg", "engine": "postgresql", "labels": {"db_instance": "shop-pg"}},
            {"id": "my", "engine": "mysql", "labels": {"db_instance": "shop-mysql", "db_engine": "mysql"}},
        ]}))
        self.assertEqual(
            diagnosis_label_allowlist(config["diagnosis"]),
            {"db_engine": ["mysql"], "db_instance": ["shop-mysql", "shop-pg"]},
        )

    def test_injected_keys_must_not_conflict(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(diagnosis={"region": "us-east-1", "targets": [{"id": "a", "engine": "mysql", "labels": {"db_instance": "a"}}]}))
        self.assertEqual(caught.exception.code, "diagnosis_injected_conflict")

    def test_targets_without_model_refused(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(manual_ai={"enabled": False, "disabled_reason": "모델 선정 전"}))
        self.assertEqual(caught.exception.code, "diagnosis_targets_without_model")


class BootstrapDeferral(unittest.TestCase):
    def test_deferred_requires_bootstrap_flag(self):
        with self.assertRaises(DeployError) as caught:
            load(support.document(amp_workspace_id="DEFERRED"))
        self.assertEqual(caught.exception.code, "deferred_not_allowed")

    def test_deferred_allowed_for_new_install_plan(self):
        config = load(support.document(
            bootstrap=True,
            eks_cluster_name="DEFERRED",
            amp_workspace_id="DEFERRED",
            role_arn="DEFERRED",
            image="DEFERRED",
            manual_ai={"enabled": False, "disabled_reason": "신규 설치 — 모델 선정 전"},
            diagnosis={},
        ))
        self.assertEqual(sorted(config.deferred), ["amp_workspace_id", "eks_cluster_name", "image", "role_arn"])


if __name__ == "__main__":
    unittest.main()
