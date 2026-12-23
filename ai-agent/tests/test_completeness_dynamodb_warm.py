"""Existing DescribeTable warm metadata: no added API, no invented throughput guarantee."""
import json
import types
import unittest
import test_completeness_dynamodb_expansion as fixture
d, desc = fixture.d, fixture.desc


class WarmMetadata(unittest.TestCase):
    def collect(self, warm, index=None):
        raw = desc("ACTIVE")
        if warm != "ABSENT": raw["WarmThroughput"] = warm
        if index is not None:
            raw["GlobalSecondaryIndexes"] = [{"IndexName": "index", "WarmThroughput": index}]
        calls = []
        def describe(**kw):
            calls.append(kw)
            return {"Table": raw}
        out = d._describe_table_context("table", include_ttl=False,
            ddb=types.SimpleNamespace(describe_table=describe))
        self.assertEqual(calls, [{"TableName": "table"}])
        return out

    def test_valid_positive_long_units_and_state(self):
        out = self.collect({"ReadUnitsPerSecond": 12000, "WriteUnitsPerSecond": 4000, "Status": "ACTIVE"})
        self.assertEqual(out["warm_throughput"]["status"], "ok")
        self.assertEqual(out["warm_throughput"]["read_units_per_second"], 12000)
        self.assertEqual(out["warm_throughput"]["write_units_per_second"], 4000)
        self.assertEqual(out["warm_throughput"]["resource_status"], "ACTIVE")
        self.assertFalse(out["warm_throughput"]["is_configured_maximum"])

    def test_absent_is_unknown_not_zero_or_disabled(self):
        out = self.collect("ABSENT")["warm_throughput"]
        self.assertEqual(out["status"], "unknown")
        self.assertIsNone(out["read_units_per_second"])
        self.assertIsNone(out["resource_status"])

    def test_bad_container_does_not_erase_other_table_metadata(self):
        for bad in ([], True, "secret", 12):
            with self.subTest(bad=bad):
                out = self.collect(bad)
                self.assertEqual(out["table_name"], "table")
                self.assertEqual(out["warm_throughput"]["status"], "unknown")
                self.assertNotIn("secret", json.dumps(out))

    def test_units_are_positive_integer_not_bool_string_or_float(self):
        for bad in (True, "12000", 1.5, 0, -1, float("nan"), float("inf"), 2**63):
            with self.subTest(bad=repr(bad)):
                out = self.collect({"ReadUnitsPerSecond": bad, "WriteUnitsPerSecond": 4000, "Status": "ACTIVE"})["warm_throughput"]
                self.assertEqual(out["status"], "partial")
                self.assertIsNone(out["read_units_per_second"])
                self.assertEqual(out["write_units_per_second"], 4000)
                json.dumps(out, allow_nan=False)

    def test_integer_precision_is_preserved(self):
        n = 2**63-1
        out = self.collect({"ReadUnitsPerSecond": n, "WriteUnitsPerSecond": n, "Status": "ACTIVE"})["warm_throughput"]
        self.assertEqual(out["read_units_per_second"], n)

    def test_unknown_status_is_not_ready(self):
        for state in (None, "FUTURE_STATE", [], True, "secret\ncontrol"):
            with self.subTest(state=state):
                out = self.collect({"ReadUnitsPerSecond": 12, "WriteUnitsPerSecond": 4, "Status": state})["warm_throughput"]
                self.assertIsNone(out["resource_status"])
                self.assertEqual(out["status"], "partial")
                self.assertNotIn("secret", json.dumps(out))

    def test_table_and_gsi_state_vocabularies_differ(self):
        warm = {"ReadUnitsPerSecond": 12, "WriteUnitsPerSecond": 4, "Status": "ARCHIVED"}
        out = self.collect(warm, warm)
        self.assertEqual(out["warm_throughput"]["resource_status"], "ARCHIVED")
        self.assertIsNone(out["global_secondary_indexes"][0]["warm_throughput"]["resource_status"])

    def test_gsi_value_does_not_inherit_table_capacity(self):
        out = self.collect({"ReadUnitsPerSecond": 12000, "WriteUnitsPerSecond": 4000, "Status": "ACTIVE"},
            {"ReadUnitsPerSecond": 100, "WriteUnitsPerSecond": 50, "Status": "UPDATING"})
        self.assertEqual(out["global_secondary_indexes"][0]["warm_throughput"]["read_units_per_second"], 100)
        self.assertEqual(out["global_secondary_indexes"][0]["warm_throughput"]["resource_status"], "UPDATING")

    def test_registry_and_safe_transport_preserve_existing_response_field(self):
        from tools.diagnostic_observation import safe_payload
        raw = desc("ACTIVE")
        raw["WarmThroughput"] = {"ReadUnitsPerSecond": 12000, "WriteUnitsPerSecond": 4000, "Status": "ACTIVE"}
        out, calls, _ = fixture.ActualCollector().collect(raw, registry=True)
        payload, meta = safe_payload(out)
        self.assertEqual(payload["table_context"]["warm_throughput"]["write_units_per_second"], 4000)
        self.assertFalse(meta["truncated"])
        self.assertEqual(len(calls), 2)


class IndependentMetadata(unittest.TestCase):
    def context(self, extra):
        raw = desc("ACTIVE")
        raw.update(extra)
        return d._describe_table_context("table", include_ttl=False,
            ddb=types.SimpleNamespace(describe_table=lambda **kw: {"Table": raw}))

    def test_absent_warm_does_not_block_billing(self):
        out = self.context({"BillingModeSummary": {"BillingMode": "PAY_PER_REQUEST"}})
        self.assertEqual(out["warm_throughput"]["status"], "unknown")
        self.assertEqual(out["billing_mode_status"], "ok")
        self.assertEqual(out["billing_mode"], "PAY_PER_REQUEST")
        self.assertEqual(out["status"], "partial")

    def test_absent_warm_does_not_block_gsi_inventory(self):
        out = self.context({"GlobalSecondaryIndexes": [{"IndexName": "index"}]})
        names, meta = d._discover_gsi_names(None, "table", out)
        self.assertEqual(names, ["index"])
        self.assertEqual(meta["source"], "describe_table")
        self.assertEqual(out["global_secondary_indexes"][0]["warm_throughput"]["status"], "unknown")

    def test_invalid_billing_is_unknown_not_authoritative(self):
        for bad in ("FUTURE", [], True):
            with self.subTest(bad=bad):
                out = self.context({"BillingModeSummary": {"BillingMode": bad}})
                self.assertEqual(out["billing_mode_status"], "unknown")
                self.assertIsNone(out["billing_mode"])

    def test_invalid_gsi_names_cannot_claim_complete_inventory(self):
        for names in ((None,), ("a/b",), ("same", "same"), ([],)):
            with self.subTest(names=names):
                out = self.context({"GlobalSecondaryIndexes": [{"IndexName": name} for name in names]})
                self.assertEqual(out["gsi_inventory_status"], "unknown")

    def test_api_failure_cannot_supply_field_success(self):
        def fail(**kw): raise RuntimeError("secret")
        out = d._describe_table_context("table", False, types.SimpleNamespace(describe_table=fail))
        self.assertEqual(out["status"], "error")
        self.assertNotEqual(out.get("billing_mode_status"), "ok")
        self.assertNotEqual(out.get("gsi_inventory_status"), "ok")
        self.assertNotIn("secret", json.dumps(out))


if __name__ == "__main__": unittest.main(verbosity=2)
