"""Actual cloudwatch modules with fake service clients; never live acceptance."""
import importlib.util
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

AI=Path(__file__).resolve().parents[1]
PROD="def get_metric_statistics(" in (AI/"tools/cloudwatch_tools.py").read_text("utf8")

def mod(name, **attrs):
    m=types.ModuleType(name)
    for k,v in attrs.items(): setattr(m,k,v)
    return m

def load(name,path):
    sp=importlib.util.spec_from_file_location(name,path)
    m=importlib.util.module_from_spec(sp);sys.modules[name]=m;sp.loader.exec_module(m)
    return m

class IntegrityTests(unittest.TestCase):
    def setUp(self):
        pkg=mod("tools");pkg.__path__=[str(AI/"tools")]
        self.env=patch.dict(sys.modules,{"tools":pkg,"strands":mod("strands",tool=lambda f:f)})
        self.env.start();self.addCleanup(self.env.stop)
        self.h=load("tools.cloudwatch_integrity",AI/"tools/cloudwatch_integrity.py")
        self.cw=load("tools.cloudwatch_tools",AI/"tools/cloudwatch_tools.py")
        self.now=datetime.now(timezone.utc)-timedelta(seconds=60)

    def test_nonfinite_and_bool_never_numeric(self):
        for value in [None,True,False,float("nan"),float("inf"),-float("inf"),10**10000,"0"]:
            with self.subTest(kind=type(value).__name__): self.assertIsNone(self.h.finite(value))
        self.assertEqual(self.h.finite(0),0)

    def test_invalid_and_duplicate_rows_mark_partial(self):
        rows=[{"Timestamp":self.now,"Average":2},{"Timestamp":self.now,"Average":3},
              {"Timestamp":self.now-timedelta(seconds=60),"Average":None},
              {"Timestamp":"not datetime","Average":0}]
        result,issues=self.h.normalize_datapoints(rows,["Average"])
        self.assertEqual(len(result),1);self.assertEqual(result[0]["Average"],2)
        self.assertIn("DUPLICATE_TIMESTAMP",issues)
        self.assertIn("MISSING_OR_INVALID_STATISTIC",issues)
        self.assertIn("INVALID_TIMESTAMP",issues)

    def test_out_of_window_and_cap(self):
        rows=[{"Timestamp":self.now,"Maximum":3}]*1441
        result,issues=self.h.normalize_datapoints(rows,["Maximum"],self.now+timedelta(seconds=1))
        self.assertFalse(result);self.assertIn("DATAPOINT_CAP",issues);self.assertIn("OUT_OF_WINDOW",issues)

    def test_exact_node_no_guess(self):
        ec=types.SimpleNamespace(describe_cache_clusters=lambda **k:{"CacheClusters":[{"CacheClusterId":"fixture","CacheNodes":[{"CacheNodeId":"0042"}]}]})
        dims=self.h.resolve_single_cache_node(ec,"fixture")
        self.assertEqual(dims[1]["Value"],"0042")
        ec.describe_cache_clusters=lambda **k:{"CacheClusters":[{"CacheClusterId":"fixture","CacheNodes":[{}]}]}
        with self.assertRaisesRegex(ValueError,"EXPLICIT_CACHE_NODE_REQUIRED"):
            self.h.resolve_single_cache_node(ec,"fixture")

    def test_topology_denied_no_fallback(self):
        def fail(**k):raise PermissionError("private")
        ec=types.SimpleNamespace(describe_cache_clusters=fail)
        with self.assertRaisesRegex(ValueError,"CACHE_TOPOLOGY_UNAVAILABLE"):
            self.h.resolve_single_cache_node(ec,"fixture")

    def test_multiple_group_nodes_not_aggregate(self):
        class Missing(Exception):response={"Error":{"Code":"CacheClusterNotFound"}}
        def miss(**k):raise Missing()
        ec=types.SimpleNamespace(describe_cache_clusters=miss,describe_replication_groups=lambda **k:{"ReplicationGroups":[{"ReplicationGroupId":"fixture","NodeGroups":[{"NodeGroupMembers":[{"CacheClusterId":"node1","CacheNodeId":"0001"},{"CacheClusterId":"node2","CacheNodeId":"0001"}]}]}]})
        with self.assertRaisesRegex(ValueError,"EXPLICIT_CACHE_NODE_REQUIRED"):
            self.h.resolve_single_cache_node(ec,"fixture")

    def test_actual_consumer_missing_values_not_zero(self):
        rows=[{"Timestamp":self.now}, {"Timestamp":self.now-timedelta(seconds=60),"Maximum":0,"Average":0}]
        client=types.SimpleNamespace(get_metric_statistics=lambda **k:{"Datapoints":rows})
        if PROD:
            with patch.object(self.cw.boto3,"client",return_value=client),patch.object(self.cw,"_resolve_cw_dim",return_value="DBInstanceIdentifier"):
                result=self.cw.get_metric_statistics("fixture","CPUUtilization")
        else:
            with patch.object(self.cw,"_get_cw_client",return_value=client),patch.object(self.cw,"_get_pi_client",return_value=None),patch.object(self.cw,"_resolve_cw_dim",return_value="DBInstanceIdentifier"):
                result=self.cw.get_database_insight_metrics("fixture","cpu")
        self.assertEqual(result["status"],"PARTIAL")
        self.assertEqual(len(result["datapoints"]),1)
        self.assertIn("MISSING_OR_INVALID_STATISTIC",result["issues"])

    def test_invalid_window_before_api(self):
        for value in [True,0,1441,float("inf"),"10"]:
            with self.subTest(value=str(value)),patch.object(self.cw.boto3,"client",side_effect=AssertionError("must not create client")):
                with self.assertRaises(ValueError):
                    if PROD:self.cw.get_metric_statistics("fixture","CPUUtilization",minutes_back=value)
                    else:self.cw.get_database_insight_metrics("fixture",period_minutes=value)

    @unittest.skipUnless(PROD,"WORKSHOP has distinct PI/CW API")
    def test_actual_generic_cache_dimensions(self):
        calls=[]
        ec=types.SimpleNamespace(describe_cache_clusters=lambda **k:{"CacheClusters":[{"CacheClusterId":"fixture","CacheNodes":[{"CacheNodeId":"0042"}]}]})
        def fetch(**k):calls.append(k);return {"Datapoints":[{"Timestamp":self.now,"Maximum":4}]}
        cw=types.SimpleNamespace(get_metric_statistics=fetch)
        with patch.object(self.cw.boto3,"client",side_effect=lambda service,**kw:ec if service=="elasticache" else cw):
            result=self.cw.get_metric_statistics("fixture","EngineCPUUtilization",namespace="AWS/ElastiCache",statistics=["Maximum"])
        self.assertEqual(result["status"],"OK")
        self.assertEqual(calls[0]["Dimensions"],[{"Name":"CacheClusterId","Value":"fixture"},{"Name":"CacheNodeId","Value":"0042"}])

    @unittest.skipIf(PROD,"PRODUCTION PI has separate group API")
    def test_pi_missing_value_next_page_not_healthy_zero(self):
        client=types.SimpleNamespace(get_resource_metrics=lambda **k:{"NextToken":"more","MetricList":[{"DataPoints":[{"Timestamp":self.now}]}]})
        with patch.object(self.cw,"_get_pi_client",return_value=client),patch.object(self.cw,"_get_cw_client",return_value=None),patch.object(self.cw,"_pi_identifier",return_value="db-fixture"):
            result=self.cw.get_database_insight_metrics("fixture")
        self.assertEqual(result["status"],"PARTIAL");self.assertFalse(result["datapoints"])
        self.assertFalse(result["statistics"]);self.assertIn("UNCONSUMED_PAGE",result["issues"])


    def test_page_repeat_and_failure_are_bounded(self):
        calls=[]
        def page(**kwargs):
            calls.append(kwargs)
            return {"Keys":[{"id":len(calls)}],"NextToken":"same"}
        rows,issues=self.h.fetch_pi_pages(types.SimpleNamespace(fetch=page),"fetch",{},"Keys")
        self.assertEqual(len(calls),2);self.assertEqual(len(rows),2)
        self.assertIn("REPEATED_OR_INVALID_PAGE_TOKEN",issues)
        calls.clear()
        def failure(**kwargs):
            calls.append(kwargs)
            if len(calls)==2:raise PermissionError("private")
            return {"Keys":[{"id":1}],"NextToken":"next"}
        rows,issues=self.h.fetch_pi_pages(types.SimpleNamespace(fetch=failure),"fetch",{},"Keys")
        self.assertEqual(rows,[{"id":1}]);self.assertEqual(issues,["PAGE_FETCH_FAILED:PermissionError"])

    @unittest.skipUnless(PROD,"WORKSHOP separate PI API")
    def test_pi_group_shape_invalid_and_sensitive(self):
        issues=[]
        rows=self.cw._extract_pi_groups({"MetricList":[{"Key":{"Metric":"db.load.avg","Dimensions":{"db.sql.id":"q1","db.sql.statement":"SECRET"}},"DataPoints":[{"Timestamp":self.now,"Value":2},{"Timestamp":self.now,"Value":4}]}]},issues)
        self.assertEqual(len(rows),1);self.assertNotIn("SECRET",str(rows))
        self.assertIn("DUPLICATE_TIMESTAMP",issues)

    @unittest.skipIf(PROD,"PRODUCTION separate PI API")
    def test_top_waits_not_full_db_total(self):
        keys=[{"Dimensions":{"db.wait_event.name":"IO","db.wait_event.type":"IO"},"Total":2}]
        client=types.SimpleNamespace(describe_dimension_keys=lambda **k:{"Keys":keys})
        with patch.object(self.cw,"_get_pi_client",return_value=client),patch.object(self.cw,"_pi_identifier",return_value="db-fixture"):
            result=self.cw.get_wait_events("fixture")
        self.assertEqual(result["observed_top_waits_aas"],2);self.assertIsNone(result["total_waits_aas"])
        self.assertEqual(result["categories"][0]["pct_scope"],"RETURNED_TOP_WAIT_EVENTS_ONLY")

    @unittest.skipIf(PROD,"PRODUCTION separate PI API")
    def test_sql_not_raw_or_mislabeled_load(self):
        keys=[{"Dimensions":{"db.sql_tokenized.id":"q1","db.sql_tokenized.statement":"SECRET"},"Total":2}]
        client=types.SimpleNamespace(describe_dimension_keys=lambda **k:{"Keys":keys})
        with patch.object(self.cw,"_get_pi_client",return_value=client),patch.object(self.cw,"_pi_identifier",return_value="db-fixture"):
            result=self.cw.get_top_sql("fixture",sort_by="calls")
        self.assertNotIn("SECRET",str(result));row=result["sql_list"][0]
        self.assertEqual(row["metric_value"],2);self.assertEqual(row["load_contribution"],2)
        self.assertEqual(row["metric"],"db.load.avg");self.assertEqual(result["sort_by"],"calls")

if __name__=="__main__":unittest.main(verbosity=2)
