"""설치기가 만든 diagnosis.json 을 '실제' 진단 백엔드 DiagnosisConfig 로 검증한다.

설치기 자체 검사만으로는 '배포 성공 / 콘솔 기동 실패' 를 막을 수 없다. 이 테스트는
스테이징된 central-console/dbops_console/diagnosis.py 를 직접 불러 계약 일치를 확인한다.
"""
import unittest

import support

from dbops_management import backend, render
from dbops_management.errors import DeployError

SOURCE = support.SOURCE


@unittest.skipUnless((SOURCE / "central-console" / "dbops_console" / "diagnosis.py").is_file(),
                     "진단 백엔드가 스테이징되지 않음")
class RealBackendAcceptsRenderedConfig(unittest.TestCase):
    def test_rendered_document_constructs_real_config(self):
        document = render.diagnosis_document(support.config())
        module, config = backend.validate_document(document, SOURCE)
        self.assertEqual(sorted(config.targets), ["workshop-pg"])
        self.assertEqual(config.targets["workshop-pg"]["engine"], "postgresql")
        self.assertEqual(config.freshness_seconds, 120.0)
        self.assertIs(config.verify_account, True)
        self.assertEqual(config.schema_version, 1)
        self.assertIsNotNone(module.DiagnosisService)

    def test_multi_engine_and_dynamodb_accepted(self):
        config = support.config(diagnosis={"targets": [
            {"id": "shop-mysql", "engine": "mysql", "labels": {"db_instance": "shop-mysql", "db_engine": "mysql"}},
            {"id": "cache", "engine": "redis", "labels": {"db_instance": "shop-redis"}},
            {"id": "orders", "engine": "dynamodb", "labels": {"table_name": "orders"}},
        ]})
        _, real = backend.validate_document(render.diagnosis_document(config), SOURCE)
        self.assertEqual(sorted(real.targets), ["cache", "orders", "shop-mysql"])

    def test_derived_allowlist_satisfies_backend(self):
        document = render.diagnosis_document(support.config())
        self.assertIn("workshop-pg", document["label_allowlist"]["db_instance"])
        document.pop("label_allowlist")
        with self.assertRaises(DeployError) as caught:
            backend.validate_document(document, SOURCE)
        self.assertEqual(caught.exception.code, "diagnosis_backend_rejected")

    def test_backend_rejects_db_identifier_axis(self):
        document = render.diagnosis_document(support.config())
        document["targets"] = [{"id": "x", "engine": "mysql", "labels": {"db_identifier": "shop"}}]
        document["label_allowlist"] = {"db_instance": ["shop"]}
        with self.assertRaises(DeployError) as caught:
            backend.validate_document(document, SOURCE)
        self.assertEqual(caught.exception.code, "diagnosis_backend_rejected")

    def test_missing_backend_is_reported(self):
        with self.assertRaises(DeployError) as caught:
            backend.validate_document(render.diagnosis_document(support.config()), SOURCE / "nope")
        self.assertEqual(caught.exception.code, "diagnosis_backend_missing")


if __name__ == "__main__":
    unittest.main()
