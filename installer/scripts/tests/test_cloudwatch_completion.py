#!/usr/bin/env python3
"""Offline CloudWatch config contract tests. No AWS calls."""
import copy
import importlib.util
from pathlib import Path
import functools
import subprocess
import sys
import tempfile
import unittest
import yaml
ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("cw_complete", ROOT / "scripts/complete-cloudwatch-config.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


class Contracts(unittest.TestCase):
    def config(self, mode="exclusive", enabled=True):
        return m.complete({"discovery": {"jobs": [
            {"type": "AWS/RDS", "metrics": [{"name": "CPUUtilization", "statistics": ["Average"]}]},
            {"type": "AWS/ElastiCache", "dimensionNameRequirements": ["CacheClusterId"]},
            {"type": "AWS/DynamoDB", "metrics": [{"name": "UserErrors"}]}]}},
            "ap-northeast-2", mode, enabled, 300)
    def groups(self, c):
        return {tuple(j["dimensionNameRequirements"]): {x["name"]:x for x in j["metrics"]}
                for j in c["discovery"]["jobs"] if j["type"] == "AWS/DynamoDB"}
    def test_exact_dimensions(self):
        g = self.groups(self.config())
        self.assertEqual(len(g), 9)
        self.assertIn("ThrottledRequests", g[("TableName", "Operation")])
        self.assertNotIn("ThrottledRequests", g[("TableName",)])
        self.assertIn("AgeOfOldestUnreplicatedRecord", g[("TableName", "DelegatedOperation")])
        self.assertIn("ReplicationLatency", g[("TableName", "ReceivingRegion")])
        self.assertIn("ReturnedRecordsCount", g[("TableName", "Operation", "StreamLabel")])
    def test_ondemand_and_source_dimensions(self):
        g = self.groups(self.config())
        for dims in (("TableName",), ("TableName", "GlobalSecondaryIndexName")):
            self.assertEqual(g[dims]["OnDemandMaxReadRequestUnits"]["statistics"], ["Maximum"])
            self.assertIn("OnDemandMaxWriteRequestUnits", g[dims])
        self.assertIn("AccountMaxTableLevelReads", {x["name"] for x in self.config()["static"][0]["metrics"]})
        self.assertIn("AccountMaxTableLevelWrites", {x["name"] for x in self.config()["static"][0]["metrics"]})
        for dims in (("TableName", "Source"), ("TableName", "GlobalSecondaryIndexName", "Source")):
            self.assertEqual(set(g[dims]), {"ConsumedWriteCapacityUnits"})
        for stale in ("OnlineIndexConsumedWriteCapacity", "OnlineIndexThrottleEvents"):
            self.assertNotIn(stale, g[("TableName", "GlobalSecondaryIndexName")])

    def test_sum_buckets_not_dropped_at_default_scrape(self):
        for interval in (60, 300, 3600):
            c = m.complete({"discovery": {"jobs": []}}, "ap-northeast-2", enabled=True, interval=interval)
            g = self.groups(c)
            metric = g[("TableName", "Operation")]["ThrottledRequests"]
            self.assertGreaterEqual(metric["period"], interval)
            self.assertGreaterEqual(metric["length"], 2 * metric["period"] + 600)
            self.assertFalse(metric["nilToZero"])

    def test_official_fis_vector_dimensions_and_stats(self):
        g = self.groups(self.config())
        self.assertEqual(g[("TableName", "Operation")]["FaultInjectionServiceInducedErrors"]["statistics"], ["Sum"])
        self.assertNotIn("FaultInjectionServiceInducedErrors", g[("TableName",)])
        self.assertEqual(set(g[("TableName", "VectorIndexName")]), {"VectorSearchRequestBytes", "VectorWriteRequestBytes"})
        essential = self.groups(self.config("essential"))
        self.assertIn("FaultInjectionServiceInducedErrors", essential[("TableName", "Operation")])
        self.assertNotIn(("TableName", "VectorIndexName"), essential)

    def test_all_sparse_metrics_use_five_minute_minimum(self):
        for interval in (60, 120, 300, 600):
            c = m.complete({"discovery": {"jobs": []}}, "ap-northeast-2", enabled=True, interval=interval)
            g = self.groups(c)
            for dims in (("TableName", "DelegatedOperation"), ("TableName", "ReceivingRegion"), ("TableName", "VectorIndexName")):
                for metric in g[dims].values():
                    self.assertGreaterEqual(metric["period"], 300)
                    self.assertEqual(metric["period"] % 300, 0)
            self.assertGreaterEqual(g[("TableName",)]["OnDemandMaxReadRequestUnits"]["period"], 300)

    def test_success_count_uses_latency_samplecount(self):
        g = self.groups(self.config())
        for dims in (("TableName", "Operation"), ("TableName", "Operation", "StreamLabel")):
            self.assertIn("SampleCount", g[dims]["SuccessfulRequestLatency"]["statistics"])
        self.assertNotIn("SampleCount", g[("TableName",)]["ConsumedReadCapacityUnits"]["statistics"])

    def test_stream_system_errors_are_not_streamlabel_dimension(self):
        g=self.groups(self.config())
        self.assertNotIn("SystemErrors",g[("TableName","Operation","StreamLabel")])
        self.assertIn("SystemErrors",g[("TableName","Operation")])
    def test_tiering_default_off_and_opt_in(self):
        c=self.config()
        self.assertFalse(any("Tier" in j.get("dimensionNameRequirements",[]) for j in c["discovery"]["jobs"]))
        enabled=m.complete(c,"ap-northeast-2",enabled=True,elasticache_tiering=True)
        tier=[j for j in enabled["discovery"]["jobs"] if "Tier" in j.get("dimensionNameRequirements",[])]
        self.assertEqual(len(tier),1)
        self.assertEqual({x["name"] for x in tier[0]["metrics"]},{"BytesUsedForCache","CurrItems"})
        self.assertEqual(enabled,m.complete(enabled,"ap-northeast-2",enabled=True,elasticache_tiering=True))
        off=m.complete(enabled,"ap-northeast-2",enabled=True)
        self.assertFalse(any("Tier" in j.get("dimensionNameRequirements",[]) for j in off["discovery"]["jobs"]))
    def test_latency_sample_contract(self):
        c={"discovery":{"jobs":[{"type":"AWS/ElastiCache","metrics":[{"name":"SuccessfulReadRequestLatency","statistics":["Average"]}]}]}}
        metric=m.complete(c,"ap-northeast-2")["discovery"]["jobs"][0]["metrics"][0]
        self.assertEqual(metric["statistics"],["Average","Maximum","SampleCount","p50","p99"])
        self.assertFalse(metric["nilToZero"])
        c["discovery"]["jobs"][0]["metrics"][0]["name"]="CPUUtilization"
        c["discovery"]["jobs"][0]["metrics"][0]["statistics"]=["p99"]
        with self.assertRaises(ValueError):m.complete(c,"ap-northeast-2")
    def test_account_not_table(self):
        c = self.config()
        self.assertFalse(any("UserErrors" in g for g in self.groups(c).values()))
        self.assertEqual(c["static"][0]["dimensions"], [])
        self.assertIn("UserErrors", {x["name"] for x in c["static"][0]["metrics"]})
    def test_valid_stats(self):
        metric = self.groups(self.config())[("TableName", "DelegatedOperation")]["ThrottledPutRecordCount"]
        self.assertNotIn("Sum", metric["statistics"])
    def test_no_false_zero(self):
        for g in self.groups(self.config()).values():
            for v in g.values(): self.assertFalse(v["nilToZero"])
    def test_essential_errors_retained(self):
        c = self.config("essential")
        self.assertEqual(len(self.groups(c)), 2)
        self.assertIn("SystemErrors", self.groups(c)[("TableName", "Operation")])
        self.assertEqual(len(c["static"][0]["metrics"]), 1)
    def test_disabled(self):
        for mode, enable in [("off",True),("full",False)]:
            c=self.config(mode,enable)
            self.assertEqual(self.groups(c), {})
            self.assertNotIn("static",c)
    def test_idempotent(self):
        c=self.config()
        self.assertEqual(m.complete(c,"ap-northeast-2",enabled=True),c)
    def test_preserve_input(self):
        c={"discovery":{"jobs":[]}};old=copy.deepcopy(c)
        m.complete(c,"ap-northeast-2",enabled=True)
        self.assertEqual(c,old)
    def test_node_dimensions(self):
        j=self.config()["discovery"]["jobs"][1]
        self.assertEqual(j["dimensionNameRequirements"],["CacheClusterId","CacheNodeId"])
    def test_interval_validation(self):
        for v in (0,59,3601):
            with self.assertRaises(ValueError): m.complete({},"ap-northeast-2",interval=v)
    def test_unique_query_contract(self):
        c=self.config();seen=set()
        for group,metrics in self.groups(c).items():
            for name,metric in metrics.items():
                self.assertNotIn((group,name),seen);seen.add((group,name))
                self.assertEqual(metric["period"],300)
                self.assertGreaterEqual(metric["length"],1200)
    def test_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"configmap.yaml"
            p.write_text(yaml.safe_dump({"apiVersion":"v1","kind":"ConfigMap","data":{"config.yml":"discovery: {jobs: null}"}}),encoding="utf-8")
            _run([sys.executable,str(ROOT/"scripts/complete-cloudwatch-config.py"),
                "--configmap",str(p),"--region","ap-northeast-2","--mode","full","--dynamodb","true"],check=True)
            c=yaml.safe_load(yaml.safe_load(p.read_text(encoding="utf-8"))["data"]["config.yml"])
            self.assertEqual(len(self.groups(c)),9)
    def test_mysql_helm_collector_contract(self):
        p = ROOT / "helm-charts/mysql-exporter/values.yaml"
        if not p.exists():
            return
        c = yaml.safe_load(p.read_text(encoding="utf-8"))["collectors"]
        self.assertTrue(c["info_schema.innodb_metrics"])
        self.assertNotIn("innodb_metrics", c)
        self.assertNotIn("perf_schema.eventsstatementshistory", c)
    def test_render_dependency_preflight(self):
        p=ROOT/("deploy.sh" if (ROOT/"deploy.sh").exists() else "deploy-all.sh")
        s=p.read_text(encoding="utf-8")
        self.assertIn("python3 -c 'import yaml'", s)
        self.assertLess(s.index("python3 -c 'import yaml'"), s.index("scripts/complete-cloudwatch-config.py"))
    def test_deploy_wiring(self):
        p=ROOT/("deploy.sh" if (ROOT/"deploy.sh").exists() else "deploy-all.sh")
        s=p.read_text(encoding="utf-8")
        self.assertIn("scripts/complete-cloudwatch-config.py",s)
        self.assertIn("--cloudwatch-concurrency=2",s)
        self.assertNotIn("DDB_METRICS=",s)
        self.assertNotIn("DDB_JOB=",s)
        self.assertNotIn("prometheus-mssql-exporter:0.7.1",s)

if __name__ == "__main__":unittest.main()
