"""Independent bounded coverage regressions. Fake AWS only."""
import json
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_db_logs import Harness, rds_instance_context, event, NOW_MS, ACCOUNT, REGION, FakeAwsError
from db_logs import collect_for_analysis, collector, discovery, config

class CoverageReview(TestCase):
    def collect(self, ctx, harness, cfg=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ai-db-logs.yaml"
            path.write_text(json.dumps(cfg or {"version":1,"enabled":True}), encoding="utf-8")
            return collect_for_analysis(ctx, {"start":NOW_MS-60000,"end":NOW_MS},
                config_path=str(path), client_factory=harness.factory, now=NOW_MS)

    def test_strict_output_budget_includes_final_metadata(self):
        for length in range(1950, 2050):
            payload = {"groups":[{"diagnostics":[{"safe":"x"*length}]}],"limits_applied":[]}
            result = collector._fit_output(payload, 2048)
            self.assertLessEqual(collector._encoded_size(result), 2048)

    def test_disabled_result_also_obeys_budget(self):
        cfg={"enabled":False,"limits":{"max_output_bytes":2048},
             "scope":{"iam_discovery_group_patterns":["/aws/rds/"+"x"*450+str(i) for i in range(32)]}}
        h=Harness()
        result=self.collect(rds_instance_context(),h,cfg)
        self.assertEqual(h.calls,[])
        self.assertLessEqual(collector._encoded_size(result),2048)

    def test_partial_parent_lookup_is_not_export_disabled(self):
        h=Harness({("rds","describe_db_instances"):{"DBInstances":[{"EnabledCloudwatchLogsExports":[]}]},
                   ("rds","describe_db_clusters"):FakeAwsError("AccessDenied")})
        ctx=rds_instance_context(engine="aurora-mysql",parent="parent")
        result=self.collect(ctx,h)
        self.assertFalse(any(g.get("status")==discovery.EXPORT_DISABLED for g in result["groups"]))

    def test_paginated_member_streams_never_claim_total(self):
        h=Harness({("rds","describe_db_instances"):{"DBInstances":[{"EnabledCloudwatchLogsExports":[]}]},
            ("rds","describe_db_clusters"):{"DBClusters":[{"EnabledCloudwatchLogsExports":["error"]}]},
            ("logs","describe_log_streams"):{"logStreams":[{"logStreamName":"mysql-std-1.error"}],"nextToken":"more"},
            ("logs","filter_log_events"):{"events":[event("[ERROR] [MY-010000] [Server] restart")]}})
        result=self.collect(rds_instance_context(engine="aurora-mysql",parent="parent"),h)
        group=next(g for g in result["groups"] if g.get("log_group"))
        self.assertFalse(group.get("counts",{}).get("is_total_for_window",False))
        self.assertFalse(result["totals"]["events_sampled_is_total"])

    def test_unverifiable_records_not_reported_empty(self):
        h=Harness({("elasticache","describe_cache_clusters"):{"CacheClusters":[{"LogDeliveryConfigurations":[{
          "LogType":"slow-log","DestinationType":"cloudwatch-logs","Status":"active","LogFormat":"json",
          "DestinationDetails":{"CloudWatchLogsDetails":{"LogGroup":"/aws/elasticache/custom"}}}]}]},
          ("logs","filter_log_events"):{"events":[event("unsupported-text secret")]}})
        ctx={"service":"elasticache","identifier":"cache-a","target_type":"node","engine":"valkey",
             "account_id":ACCOUNT,"region":REGION}
        result=self.collect(ctx,h)
        group=next(g for g in result["groups"] if g.get("log_group"))
        self.assertNotEqual(group["status"],discovery.EMPTY_WINDOW)
        self.assertFalse(group["counts"]["is_total_for_window"])

    def test_unqueried_export_prevents_global_total_claim(self):
        def logs(kwargs):
            if kwargs["logGroupName"].endswith("/slowquery"):
                raise FakeAwsError("AccessDenied")
            return {"events":[event("[ERROR] [MY-010000] [Server] restart")]}
        h=Harness({("rds","describe_db_instances"):{"DBInstances":[{"EnabledCloudwatchLogsExports":["error","slowquery"]}]},
                   ("logs","filter_log_events"):logs})
        result=self.collect(rds_instance_context(),h)
        self.assertFalse(result["totals"]["events_sampled_is_total"])
        self.assertNotEqual(result["status"],discovery.COLLECTED)

    def test_sdk_attempt_budget_is_initial_plus_configured_retries(self):
        sdk=config.default_config()["sdk"]
        with mock.patch("boto3.client") as client:
            collector._Clients(None,REGION,sdk)._default("logs")
        retries=client.call_args.kwargs["config"].retries
        self.assertEqual(retries.get("total_max_attempts"),sdk["retries"]+1)
