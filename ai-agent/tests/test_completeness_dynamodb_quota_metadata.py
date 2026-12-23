"""Existing usage quota metadata, same read-only response, no added AWS API."""
import json
import unittest
from unittest.mock import patch
import test_completeness_dynamodb_integrity as fixture
d, Pages = fixture.d, fixture.Pages

class QuotaMetadata(unittest.TestCase):
    def quota(self, **extra):
        return dict({"QuotaCode":"L-0001", "Value":40000.0, "Unit":"Count", "Adjustable":True,
            "GlobalQuota":False, "QuotaAppliedAtLevel":"ACCOUNT",
            "UsageMetric":{"MetricName":"TableCount","MetricNamespace":"AWS/Usage",
                "MetricStatisticRecommendation":"Maximum","MetricDimensions":{"Class":"None"}}}, **extra)
    def resolve(self, *rows):
        return d._resolve_usage_metric_sources(Pages([{"Quotas":list(rows)}]))
    def test_existing_response_fields_preserved(self):
        m=self.resolve(self.quota())[0]["quota_metadata"]
        self.assertEqual(m["value"],40000.0)
        self.assertEqual(m["unit"],"Count")
        self.assertTrue(m["adjustable"])
        self.assertFalse(m["global_quota"])
        self.assertEqual(m["applied_at_level"],"ACCOUNT")
        self.assertFalse(m["utilization_computed"])
    def test_missing_is_not_zero_or_unadjustable(self):
        q=self.quota()
        for k in ("Value","Unit","Adjustable"): q.pop(k)
        m=self.resolve(q)[0]["quota_metadata"]
        self.assertEqual(m["status"],"unknown")
        self.assertIsNone(m["value"])
        self.assertIsNone(m["adjustable"])
    def test_invalid_number_refuses_without_losing_usage_source(self):
        for bad in (True,"123",-1,float("nan"),float("inf"),[],10**400):
            with self.subTest(bad=repr(bad)):
                out=self.resolve(self.quota(Value=bad))
                self.assertEqual(out[0]["metric_name"],"TableCount")
                self.assertIsNone(out[0]["quota_metadata"]["value"])
                json.dumps(out,allow_nan=False)
    def test_zero_false_and_fraction_are_observed_values(self):
        for value in (0,0.5):
            m=self.resolve(self.quota(Value=value,Adjustable=False))[0]["quota_metadata"]
            self.assertEqual(m["value"],value)
            self.assertIs(m["adjustable"],False)
            self.assertEqual(m["status"],"ok")
    def test_invalid_unit_boolean_and_level_refuse(self):
        m=self.resolve(self.quota(Unit="secret\n",Adjustable=1,GlobalQuota="false",QuotaAppliedAtLevel=[]))[0]["quota_metadata"]
        self.assertIsNone(m["unit"]); self.assertIsNone(m["adjustable"])
        self.assertIsNone(m["global_quota"]); self.assertIsNone(m["applied_at_level"])
        self.assertNotIn("secret",json.dumps(m))
    def test_conflicting_quota_for_one_metric_is_not_first_wins(self):
        out=self.resolve(self.quota(),self.quota(Value=50000))
        self.assertEqual(len(out),1)
        self.assertIn("QUOTA_METADATA_CONFLICT",out.issues)
        self.assertIsNone(out[0]["quota_metadata"]["value"])
        self.assertTrue(out[0]["quota_metadata"]["conflict"])
    def test_identical_duplicate_does_not_conflict(self):
        out=self.resolve(self.quota(),self.quota())
        self.assertEqual(len(out),1); self.assertEqual(out.issues,[])
    def test_actual_tool_and_safe_transport_preserve_metadata(self):
        from tools.diagnostic_observation import safe_payload
        q=self.quota()
        with patch.dict(d.os.environ,{d._USAGE_ENABLE_ENV:"enabled"}), patch.object(d,"_get_cw_client",return_value=object()), patch.object(d,"_get_service_quotas_client",return_value=Pages([{"Quotas":[q]}])), patch.object(d,"_list_dimension_combos",return_value=[]), patch.object(d,"_fetch",side_effect=lambda cw,queries,*a:{r[0]:{"status":"ok","value":3} for r in queries}):
            out=d.get_dynamodb_usage_quota_metrics()
        payload,meta=safe_payload(out)
        self.assertEqual(payload["resolved_usage_metrics"][0]["quota_metadata"]["value"],40000)
        self.assertEqual(payload["results"][0]["result"]["value"],3)
        self.assertFalse(meta["truncated"])
        self.assertNotIn("utilization_percent",json.dumps(payload))

if __name__=="__main__": unittest.main(verbosity=2)
