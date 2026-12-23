"""Engine annotation uses local files and supplied observations only, never live queries."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dbops_console import engine_monitoring as em, environment, target_inventory as ti
from test_target_inventory import Fixture, NOW, REGISTRY, DAILY, observation, series


def payload():
    return {"variant": "production", "monitoring": {
        "supported": True, "auto_discovery_enabled": True,
        "engines": [{"engine": engine, "enabled": engine in ("mysql", "postgresql"),
                     "supported": engine != "oracle"} for engine in
                    ("mysql", "postgresql", "sqlserver", "oracle", "redis", "dynamodb")],
        "excluded_identifiers": {"supported": True, "items": []}},
        "scope": {"sentinel": [1]}, "notes": ["unchanged"]}


def by_engine(result):
    return {row["engine"]: row for row in result["monitoring"]["engines"]}


class Annotation(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()
        self.addCleanup(self.fx.close)
        self.fx.write("central-console/manual-targets/registry.yaml", REGISTRY + '''  - id: ora-one
    engine: oracle
    host: 10.0.0.11
    service_name: ORCL
    secret: {name: oracle-credential}
''')
        self.fx.write(ti.DAILY_CONFIG, DAILY)
        exclusion_lib = Path(__file__).resolve().parents[2] / "scripts/lib/dbops_target_exclusions.py"
        self.fx.write("scripts/lib/dbops_target_exclusions.py", exclusion_lib.read_text(encoding="utf-8"))

    def annotate(self, obs=None, data=None):
        with mock.patch.object(ti.time, "time", return_value=NOW):
            return em.annotate(self.fx.root, data or payload(), obs)

    def test_registration_never_means_up_and_input_is_not_mutated(self):
        data = payload()
        before = deepcopy(data)
        with mock.patch.object(ti.Observer, "read", side_effect=AssertionError("no live reads")):
            result = self.annotate(data=data)
        self.assertEqual(data, before)
        self.assertIsNot(result["scope"], data["scope"])
        rows = by_engine(result)
        self.assertTrue(all(row["observed_status"] == "unknown" for row in rows.values()))
        self.assertIsNone(rows["sqlserver"]["observed_counts"]["up"])
        self.assertIsNone(rows["sqlserver"]["observed_counts"]["unknown"])
        self.assertEqual(rows["redis"]["registered_counts"]["manual"], 1)
        self.assertEqual(rows["oracle"]["registered_counts"]["manual"], 1)
        self.assertEqual(rows["mysql"]["registered_counts"]["static"], 1)
        self.assertEqual(rows["postgresql"]["registered_counts"]["daily"], 1)
        self.assertFalse(rows["oracle"]["supported"])
        self.assertFalse(rows["oracle"]["enabled"])
        self.assertTrue(rows["oracle"]["manual_supported"])
        self.assertTrue(rows["oracle"]["manual_only"])

    def test_sqlserver_observation_is_independent_of_discovery_toggle(self):
        obs = observation([series("sql-one", engine="mssql", job="mssql")])
        row = by_engine(self.annotate(obs))["sqlserver"]
        self.assertEqual(row["observed_status"], "up")
        self.assertFalse(row["configured"] or row["enabled"] or row["discovery_enabled"])
        self.assertEqual(row["observed_counts"], {"up": 1, "down": 0, "unknown": 0})
        self.assertIn("DB 연결 정상 판정은 아닙니다", row["observed_reason"])

    def test_saved_exclusions_are_not_reported_as_failed_collection_and_restore_after_include(self):
        from dbops_console import target_exclusions
        from test_target_inventory import ACCOUNT, CLUSTER, REGION
        selectors = [
            {"source": "manual", "engine": "valkey", "instance": "vk-one"},
            {"source": "aws", "engine": "mysql", "instance": "prod-mysql", "account_id": ACCOUNT,
             "region": REGION, "cluster": CLUSTER},
        ]
        lib = target_exclusions._library(self.fx.root)
        self.fx.write(lib.OVERLAY_RELPATH, lib.render_overlay(selectors))
        rows = by_engine(self.annotate(observation([])))
        for family in ("mysql", "redis"):
            with self.subTest(family=family):
                self.assertEqual(rows[family]["observed_status"], "excluded")
                self.assertEqual(rows[family]["excluded_count"], 1)
                self.assertIn("게시·수집 중단", rows[family]["observed_reason"])
        self.fx.write(lib.OVERLAY_RELPATH, lib.render_overlay([]))
        obs = observation([series("prod-mysql"), series("vk-one", engine="valkey", job="redis-manual",
                         source=ti.MANUAL_DB_SOURCE, account=None, region=None) | {
                         "redis_up": {"value": 1, "sample_ts": NOW-5}}])
        rows = by_engine(self.annotate(obs))
        self.assertEqual(rows["mysql"]["observed_status"], "up")
        self.assertEqual(rows["redis"]["observed_status"], "up")
        self.assertEqual(rows["mysql"]["excluded_count"], 0)

    def test_invalid_exclusions_do_not_claim_up_or_excluded(self):
        from dbops_console import target_exclusions
        lib = target_exclusions._library(self.fx.root)
        self.fx.write(lib.OVERLAY_RELPATH, "targets: [broken\n")
        row = by_engine(self.annotate(observation([series("prod-mysql")])))["mysql"]
        self.assertEqual(row["observed_status"], "unknown")
        self.assertIsNone(row["excluded_count"])
        self.assertIsNone(row["observed_counts"]["up"])

    def test_exclusion_saved_but_live_series_up_remains_visible(self):
        from dbops_console import target_exclusions
        from test_target_inventory import ACCOUNT, CLUSTER, REGION
        lib = target_exclusions._library(self.fx.root)
        self.fx.write(lib.OVERLAY_RELPATH, lib.render_overlay([
            {"source": "aws", "engine": "mysql", "instance": "prod-mysql", "account_id": ACCOUNT,
             "region": REGION, "cluster": CLUSTER}]))
        row = by_engine(self.annotate(observation([series("prod-mysql")])))["mysql"]
        self.assertEqual(row["observed_status"], "up")
        self.assertEqual(row["excluded_count"], 1)

    def test_inventory_errors_never_use_empty_counts_or_leak_registry_text(self):
        self.fx.write(ti.DAILY_CONFIG, "daily: [unexpected, structure]\n")
        self.fx.write("central-console/manual-targets/registry.yaml", "secret-marker-invalid-yaml: [\n")
        result = ti.read(self.fx.root)
        sources = {item["id"]: item for item in result["sources"]}
        self.assertEqual(sources["daily_declared"]["status"], "error")
        self.assertIsNone(sources["daily_declared"]["count"])
        self.assertNotIn("secret-marker-invalid-yaml", sources["manual_registry"]["reason"])
        self.assertIn("source_error:daily_declared", result["coverage"]["reasons"])

    def test_future_observation_envelope_is_explained_not_healthy(self):
        obs = observation([series("prod-mysql")], epoch=NOW+999)
        with mock.patch.object(ti.time, "time", return_value=NOW):
            result = ti.read(self.fx.root, obs)
        self.assertIn("observation_future", result["coverage"]["reasons"])
        self.assertEqual(by_engine(self.annotate(obs))["mysql"]["observed_status"], "unknown")

    def test_global_discovery_gate_does_not_change_configured_or_observed(self):
        data = payload()
        data["monitoring"]["auto_discovery_enabled"] = False
        row = by_engine(self.annotate(observation([series("prod-mysql")]), data))["mysql"]
        self.assertTrue(row["configured"])
        self.assertFalse(row["discovery_enabled"])
        self.assertEqual(row["observed_status"], "up")

    def test_manual_oracle_shares_scoped_inventory_path(self):
        obs = observation([series("ora-one", engine="oracle", job="oracle-manual",
                                 source=ti.MANUAL_DB_SOURCE, account=None, region=None)])
        row = by_engine(self.annotate(obs))["oracle"]
        self.assertEqual(row["observed_status"], "up")
        self.assertFalse(row["supported"])
        self.assertIn("수동/정적", row["registration_note"])

    def test_redis_up_is_required_and_failure_is_visible(self):
        for connection, expected in ((None, "unknown"), ({"value": 0, "sample_ts": NOW-5}, "down"),
                                     ({"value": 1, "sample_ts": NOW-5}, "up"),
                                     ({"value": 1, "sample_ts": NOW-999}, "unknown")):
            with self.subTest(connection=connection):
                item = series("vk-one", engine="valkey", job="redis-manual",
                              source=ti.MANUAL_DB_SOURCE, account=None, region=None)
                if connection:
                    item["redis_up"] = connection
                row = by_engine(self.annotate(observation([item])))["redis"]
                self.assertEqual(row["observed_status"], expected)


    def test_mixed_valkey_connection_failure_and_unknown_are_not_up(self):
        connected = series("vk-one", engine="valkey", job="redis-manual", pod="a",
                           source=ti.MANUAL_DB_SOURCE, account=None, region=None)
        failed = series("vk-one", engine="valkey", job="redis-manual", pod="b",
                        source=ti.MANUAL_DB_SOURCE, account=None, region=None)
        connected["redis_up"] = {"value": 1, "sample_ts": NOW-5}
        failed["redis_up"] = {"value": 0, "sample_ts": NOW-5}
        row = by_engine(self.annotate(observation([connected, failed])))["redis"]
        self.assertEqual(row["observed_status"], "down")
        self.assertEqual(row["observed_counts"], {"up": 0, "down": 1, "unknown": 0})
        failed.pop("redis_up")
        row = by_engine(self.annotate(observation([connected, failed])))["redis"]
        self.assertEqual(row["observed_status"], "unknown")
        self.assertEqual(row["observed_counts"], {"up": 0, "down": 0, "unknown": 1})

    def test_stale_observation_envelope_cannot_promote_inconsistent_new_samples(self):
        for epoch in (NOW - 999, NOW + 999):
            with self.subTest(epoch=epoch):
                obs = observation([series("prod-mysql", stamp=NOW - 10)], epoch=epoch)
                row = by_engine(self.annotate(obs))["mysql"]
                self.assertEqual(row["observed_status"], "unknown")
                self.assertIsNone(row["observed_counts"]["up"])

    def test_stale_missing_failed_refresh_and_dynamodb_stay_unknown(self):
        for obs in (None, observation([]), observation([series("prod-mysql", stamp=NOW-999)]),
                    ti.unavailable_observation("failed refresh", now=NOW)):
            with self.subTest(observation=obs):
                rows = by_engine(self.annotate(obs))
                self.assertEqual(rows["mysql"]["observed_status"], "unknown")
                self.assertEqual(rows["dynamodb"]["observed_status"], "unknown")
                self.assertIn("CloudWatch", rows["dynamodb"]["observed_reason"])

    def test_down_dominates_partial_failures_and_unknown_blocks_up(self):
        obs = observation([series("sql-one", engine="mssql", job="mssql", pod="a"),
                           series("sql-one", engine="mssql", job="mssql", pod="b", value=0)])
        self.assertEqual(by_engine(self.annotate(obs))["sqlserver"]["observed_status"], "down")
        obs["series"][1]["sample_ts"] = NOW - 999
        self.assertEqual(by_engine(self.annotate(obs))["sqlserver"]["observed_status"], "unknown")

    def test_bad_registration_is_unknown_not_zero(self):
        self.fx.write("central-console/manual-targets/registry.yaml", "targets: [broken\n")
        rows = by_engine(self.annotate(observation([series("prod-mysql")])))
        self.assertIsNone(rows["oracle"]["registered_counts"]["manual"])
        self.assertEqual(rows["mysql"]["observed_status"], "unknown")

    def test_real_environment_output_is_accepted_without_discovery_changes(self):
        with mock.patch.object(environment, "_variant", return_value="production"), \
                mock.patch.object(environment, "_read_schedules", return_value={}), \
                mock.patch.object(environment, "_read_assignments", return_value={}):
            source = environment.read(self.fx.root)
        result = self.annotate(data=source)
        self.assertEqual([(r["engine"], r["enabled"], r["supported"]) for r in source["monitoring"]["engines"]],
                         [(r["engine"], r["enabled"], r["supported"]) for r in result["monitoring"]["engines"]])
        self.assertEqual(source["scope"], result["scope"])


    def test_bound_oracle_scrape_setting_scope_is_preserved_not_discovery(self):
        data = payload()
        oracle = next(row for row in data["monitoring"]["engines"] if row["engine"] == "oracle")
        oracle.update(enabled=True, supported=True, setting_scope="manual_static_scrape")
        data["monitoring"]["engines"][0]["setting_scope"] = "discovery_and_scrape"
        rows = by_engine(self.annotate(data=data))
        self.assertTrue(rows["oracle"]["configured"])
        self.assertFalse(rows["oracle"]["discovery_enabled"])
        self.assertFalse(rows["oracle"]["manual_only"])
        self.assertEqual(rows["oracle"]["setting_scope"], "manual_static_scrape")
        self.assertEqual(rows["mysql"]["setting_scope"], "discovery_and_scrape")

    def test_partial_observation_cannot_make_engine_up(self):
        row = by_engine(self.annotate(observation([series("prod-mysql")], status="partial")))["mysql"]
        self.assertEqual(row["observed_status"], "unknown")


    def test_partial_source_and_missing_daily_counts_are_unknown_not_zero(self):
        self.fx.write("config.yaml", "databases:\n  aurora_mysql: wrong-type\n")
        (self.fx.root / ti.DAILY_CONFIG).unlink()
        rows = by_engine(self.annotate())
        self.assertIsNone(rows["mysql"]["registered_counts"]["static"])
        self.assertIsNone(rows["postgresql"]["registered_counts"]["daily"])

    def test_workshop_missing_oracle_row_is_manual_only_and_unknown_gate(self):
        fx = Fixture("workshop")
        self.addCleanup(fx.close)
        data = payload()
        data["monitoring"].pop("auto_discovery_enabled")
        data["monitoring"]["engines"] = data["monitoring"]["engines"][:2]
        rows = by_engine(em.annotate(fx.root, data))
        self.assertTrue(rows["oracle"]["manual_only"])
        self.assertIsNone(rows["mysql"]["discovery_enabled"])


if __name__ == "__main__":
    unittest.main()
