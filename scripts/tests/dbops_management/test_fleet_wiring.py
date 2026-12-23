"""fleet 진단 배선(설치기 쪽) 계약.

백엔드(fleet-patch)와 글자 단위로 맞춘 키만 통과시키고, 그대로 전달한다:
  - diagnosis.targets[].cloudwatch_db_instance_identifier (target 최상위, RDS 차원 '명시')
  - diagnosis.fleet.inventory [{id, engine}] (모집단 선언, 설치기가 만들지 않음)
설치기는 db_instance 라벨을 RDS 식별자로 유추하지 않는다 — 매핑이 없으면 전달하지 않고,
백엔드가 excluded[identifier_unmapped] 로 남긴다.
"""
import unittest

import support

from dbops_management import provision, render
from dbops_management.config import load
from dbops_management.errors import DeployError

TARGET = {"id": "mysql-prod-1", "engine": "mysql", "labels": {"db_instance": "mysql-prod-1"}}
MAPPED = dict(TARGET, cloudwatch_db_instance_identifier="mysql-prod-1")
INVENTORY = [{"id": "mysql-prod-1", "engine": "mysql"}, {"id": "pg-prod-2", "engine": "postgresql"}]


def document(targets, **diagnosis):
    return support.document(diagnosis=dict(diagnosis, targets=targets))


class TargetMapping(unittest.TestCase):
    def test_mapping_is_optional_and_not_inferred(self):
        config = load(document([TARGET]))
        self.assertEqual(config.cloudwatch_mapped_targets, [])
        target = render.diagnosis_document(config)["targets"][0]
        self.assertNotIn("cloudwatch_db_instance_identifier", target)

    def test_explicit_mapping_is_passed_through(self):
        config = load(document([MAPPED]))
        self.assertEqual(config.cloudwatch_mapped_targets, [("mysql-prod-1", "mysql-prod-1")])
        target = render.diagnosis_document(config)["targets"][0]
        self.assertEqual(target["cloudwatch_db_instance_identifier"], "mysql-prod-1")

    def test_label_and_identifier_may_differ(self):
        target = dict(TARGET, labels={"db_instance": "amp-label"},
                      cloudwatch_db_instance_identifier="rds-identifier")
        config = load(document([target]))
        rendered = render.diagnosis_document(config)["targets"][0]
        self.assertEqual(rendered["labels"]["db_instance"], "amp-label")
        self.assertEqual(rendered["cloudwatch_db_instance_identifier"], "rds-identifier")

    def test_identifier_format_is_checked(self):
        for value in ("", "1-starts-with-digit", "double--hyphen", "ends-with-", "a" * 64, 7):
            with self.subTest(value=value):
                with self.assertRaises(DeployError) as caught:
                    load(document([dict(TARGET, cloudwatch_db_instance_identifier=value)]))
                self.assertEqual(caught.exception.code, "diagnosis_target_cloudwatch_identifier")

    def test_dynamodb_target_may_not_carry_the_rds_key(self):
        target = {"id": "orders", "engine": "dynamodb", "labels": {"table_name": "orders"},
                  "cloudwatch_db_instance_identifier": "orders"}
        with self.assertRaises(DeployError) as caught:
            load(document([target]))
        self.assertEqual(caught.exception.code, "diagnosis_target_cloudwatch_engine")

    def test_unknown_target_keys_still_refused(self):
        with self.assertRaises(DeployError) as caught:
            load(document([dict(TARGET, cloudwatch_identifier="typo")]))
        self.assertEqual(caught.exception.code, "diagnosis_target_unknown_keys")


class FleetInventory(unittest.TestCase):
    def test_absent_fleet_means_unconfigured(self):
        config = load(document([TARGET]))
        self.assertEqual(config.fleet_inventory, [])
        self.assertNotIn("fleet", render.diagnosis_document(config))

    def test_inventory_is_passed_through_verbatim(self):
        config = load(document([TARGET], fleet={"inventory": INVENTORY}))
        self.assertEqual(config.fleet_inventory, INVENTORY)
        self.assertEqual(render.diagnosis_document(config)["fleet"], {"inventory": INVENTORY})

    def test_inventory_is_not_derived_from_targets(self):
        config = load(document([MAPPED]))
        self.assertEqual(config.fleet_inventory, [])

    def test_schema_violations_refused(self):
        cases = [
            ({"inventory": []}, "diagnosis_fleet_inventory"),
            ({"inventory": {}}, "diagnosis_fleet_inventory"),
            ({"targets": INVENTORY}, "diagnosis_fleet_unknown_keys"),
            ([], "diagnosis_fleet_invalid"),
            ({"inventory": [{"id": "a", "engine": "mysql", "labels": {}}]}, "diagnosis_fleet_item_unknown_keys"),
            ({"inventory": [{"id": "a", "engine": "mongodb"}]}, "diagnosis_fleet_item_engine"),
            ({"inventory": [{"engine": "mysql"}]}, "diagnosis_fleet_item_id"),
            ({"inventory": [{"id": "-bad", "engine": "mysql"}]}, "diagnosis_fleet_item_id"),
            ({"inventory": [{"id": "a", "engine": "mysql"}, {"id": "a", "engine": "mysql"}]},
             "diagnosis_fleet_item_duplicate"),
        ]
        for fleet, code in cases:
            with self.subTest(fleet=fleet):
                with self.assertRaises(DeployError) as caught:
                    load(document([TARGET], fleet=fleet))
                self.assertEqual(caught.exception.code, code)

    def test_flat_fleet_knobs_are_optional_integers(self):
        config = load(document([TARGET], fleet_max_targets=20, fleet_deadline_seconds=30))
        rendered = render.diagnosis_document(config)
        self.assertEqual(rendered["fleet_max_targets"], 20)
        self.assertEqual(rendered["fleet_deadline_seconds"], 30)
        self.assertNotIn("fleet_max_queries", rendered)
        for bad in (0, -1, 1.5, True, "20"):
            with self.subTest(bad=bad):
                with self.assertRaises(DeployError) as caught:
                    load(document([TARGET], fleet_max_targets=bad))
                self.assertEqual(caught.exception.code, "diagnosis_knob_number")


class BootstrapPassthrough(unittest.TestCase):
    """컨테이너 기동 단계가 매핑/모집단을 깎지 않는다(ConfigMap → /state 바이트 동일)."""

    def test_sync_config_keeps_mapping_and_inventory(self):
        import json
        from pathlib import Path
        import tempfile

        import bootstrap

        config = load(document([MAPPED], fleet={"inventory": INVENTORY}))
        work = Path(tempfile.mkdtemp(prefix="dbops-fleet-"))
        config_dir, state_dir = work / "config", work / "state"
        config_dir.mkdir()
        state_dir.mkdir()
        (config_dir / "diagnosis.json").write_text(render.diagnosis_json(config), encoding="utf-8")

        class Args:
            pass

        args = Args()
        args.config_dir, args.state_dir = str(config_dir), str(state_dir)
        self.assertEqual(bootstrap.sync_config(args), 0)
        delivered = json.loads((state_dir / "diagnosis.json").read_text(encoding="utf-8"))
        self.assertEqual(delivered["fleet"], {"inventory": INVENTORY})
        self.assertEqual(delivered["targets"][0]["cloudwatch_db_instance_identifier"], "mysql-prod-1")


class CloudWatchPermission(unittest.TestCase):
    def sids(self, config):
        return {item["Sid"]: item for item in provision.permission_policy(config)["Statement"]}

    def test_no_cloudwatch_without_explicit_rds_mapping(self):
        self.assertNotIn("CloudWatchReadForMappedRdsTargets", self.sids(load(document([TARGET]))))

    def test_inventory_alone_does_not_grant_cloudwatch(self):
        config = load(document([TARGET], fleet={"inventory": INVENTORY}))
        self.assertNotIn("CloudWatchReadForMappedRdsTargets", self.sids(config))

    def test_mapped_target_grants_get_metric_data_only(self):
        sids = self.sids(load(document([MAPPED])))
        statement = sids["CloudWatchReadForMappedRdsTargets"]
        self.assertEqual(statement["Action"], ["cloudwatch:GetMetricData"])
        self.assertNotIn("cloudwatch:ListMetrics", statement["Action"])
        self.assertEqual(statement["Resource"], "*")

    def test_dynamodb_statement_is_unchanged(self):
        target = {"id": "orders", "engine": "dynamodb", "labels": {"table_name": "orders"}}
        sids = self.sids(load(document([target])))
        self.assertEqual(sorted(sids["CloudWatchReadForDynamoDbTargets"]["Action"]),
                         ["cloudwatch:GetMetricData", "cloudwatch:ListMetrics"])


if __name__ == "__main__":
    unittest.main()
