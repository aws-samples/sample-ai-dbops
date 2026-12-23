"""list_elasticache_clusters 상세(VK02-B 로그 전달 목적지, VK04-B NodeGroup/멤버 식별자) 오프라인 검증.

AWS 를 호출하지 않는다. 클라이언트 대역은 DescribeReplicationGroups paginator 외의 속성 접근을
즉시 실패시켜 "같은 응답만 재사용한다(추가 API/로그 읽기 없음)"를 고정한다.
"""

import importlib.util
import inspect
import json
import os
import sys
import types
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT = os.path.dirname(_HERE)
_MODULE_PATH = os.path.join(_AGENT, "tools", "elasticache_diagnostic_tools.py")
_MANIFEST_PATH = os.path.join(_AGENT, "diagnostics", "registry_manifest.json")

if "strands" not in sys.modules:
    _stub = types.ModuleType("strands")
    _stub.tool = lambda fn: fn
    sys.modules["strands"] = _stub

_spec = importlib.util.spec_from_file_location("ec_list_detail_contract", _MODULE_PATH)
e = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(e)

_MEMBER_KEYS = {"cache_cluster_id", "cache_node_id", "role"}


class _Pages:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **kwargs):
        if kwargs:
            raise AssertionError("목록 조회에 인자를 붙이지 않는다: %r" % kwargs)
        for page in self.pages:
            yield page


class OnlyDescribeReplicationGroups:
    def __init__(self, groups):
        self._pages = [{"ReplicationGroups": groups}]
        self.paginators = []

    def get_paginator(self, name):
        self.paginators.append(name)
        if name != "describe_replication_groups":
            raise AssertionError("추가 API 를 호출해서는 안 된다: %s" % name)
        return _Pages(self._pages)

    def __getattr__(self, name):
        raise AssertionError("허용되지 않은 클라이언트 접근: %s" % name)


def rg(rg_id="rg-a", **extra):
    base = {"ReplicationGroupId": rg_id, "Status": "available", "Engine": "valkey"}
    base.update(extra)
    return base


def member(cluster_id, node_id="0001", role=None, **extra):
    m = {"CacheClusterId": cluster_id, "CacheNodeId": node_id,
         "PreferredAvailabilityZone": "ap-northeast-2a",
         "ReadEndpoint": {"Address": "%s.example" % cluster_id, "Port": 6379}}
    if role is not None:
        m["CurrentRole"] = role
    m.update(extra)
    return m


class Base(unittest.TestCase):
    def run_list(self, groups):
        client = OnlyDescribeReplicationGroups(groups)
        original_ec, original_cw = e._get_ec_client, e._get_cw_client
        e._get_ec_client = lambda: client
        e._get_cw_client = lambda: (_ for _ in ()).throw(AssertionError("CloudWatch 호출 금지"))
        self.addCleanup(setattr, e, "_get_ec_client", original_ec)
        self.addCleanup(setattr, e, "_get_cw_client", original_cw)
        out = e.list_elasticache_clusters(include_standalone=False, include_serverless=False)
        self.assertEqual(client.paginators, ["describe_replication_groups"])
        return out


class LogDeliveryDetails(Base):
    def test_whitelisted_destinations_and_existing_count_kept(self):
        out = self.run_list([rg(LogDeliveryConfigurations=[
            {"LogType": "slow-log", "DestinationType": "cloudwatch-logs", "LogFormat": "json",
             "Status": "active", "Message": "free text must not leak",
             "DestinationDetails": {"CloudWatchLogsDetails": {"LogGroup": "/ec/slow"},
                                    "KinesisFirehoseDetails": {"DeliveryStream": "ignored"}}},
            {"LogType": "engine-log", "DestinationType": "kinesis-firehose", "LogFormat": "text",
             "Status": "enabling",
             "DestinationDetails": {"KinesisFirehoseDetails": {"DeliveryStream": "fh-engine"}}},
        ])])
        entry = out["clusters"][0]
        self.assertEqual(entry["log_delivery_configurations"], 2)
        ld = entry["log_delivery"]
        self.assertEqual(ld["state"], "reported")
        self.assertFalse(ld["log_content_read"])
        self.assertEqual((ld["total"], ld["returned"], ld["truncated"]), (2, 2, False))
        self.assertEqual(ld["entries"][0], {"log_type": "slow-log",
                                            "destination_type": "cloudwatch-logs",
                                            "log_format": "json", "status": "active",
                                            "cloudwatch_log_group": "/ec/slow"})
        self.assertEqual(ld["entries"][1], {"log_type": "engine-log",
                                            "destination_type": "kinesis-firehose",
                                            "log_format": "text", "status": "enabling",
                                            "firehose_delivery_stream": "fh-engine"})
        self.assertNotIn("free text", json.dumps(out, ensure_ascii=False))
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["detail_truncated"], {})
        self.assertEqual(out["detail_incomplete"], {"topology_not_reported": 1})

    def test_absent_field_is_unknown_not_disabled(self):
        out = self.run_list([rg("rg-absent"), rg("rg-empty", LogDeliveryConfigurations=[])])
        absent, empty = (c["log_delivery"] for c in out["clusters"])
        self.assertEqual(absent["state"], "not_reported")
        self.assertIsNone(absent["total"])
        self.assertIn("단정하지 않는다", absent["note"])
        self.assertEqual(empty["state"], "empty_in_response")
        self.assertEqual(empty["total"], 0)
        self.assertIn("slowlog 비활성", empty["note"])
        self.assertIsNone(out["clusters"][0]["log_delivery_configurations"])
        self.assertEqual(out["clusters"][1]["log_delivery_configurations"], 0)
        self.assertEqual(out["detail_incomplete"]["log_delivery_not_reported"], 1)
        for c in out["clusters"]:
            self.assertNotIn("disabled", json.dumps(c["log_delivery"]))

    def test_missing_invalid_and_oversize_values_are_flagged_not_guessed(self):
        out = self.run_list([rg(LogDeliveryConfigurations=[
            {"LogType": "slow-log", "DestinationType": "cloudwatch-logs", "Status": 7,
             "DestinationDetails": {"CloudWatchLogsDetails": {"LogGroup": "g" * 300}}},
            {"LogType": "slow-log", "DestinationType": "new-destination", "Status": "error"},
            "not-a-dict",
        ])])
        first, second, third = out["clusters"][0]["log_delivery"]["entries"]
        self.assertIsNone(first["log_format"])
        self.assertEqual(first["unknown_fields"], ["log_format"])
        self.assertIsNone(first["status"])
        self.assertEqual(first["invalid_fields"], ["status"])
        self.assertIsNone(first["cloudwatch_log_group"])
        self.assertEqual(first["oversize_fields"], ["cloudwatch_log_group"])
        self.assertEqual(second["destination_type"], "new-destination")
        self.assertEqual(second["status"], "error")
        self.assertIn("destination", second["unknown_fields"])
        self.assertEqual(third, {"invalid_entry": True})
        ld = out["clusters"][0]["log_delivery"]
        self.assertIsNone(ld["total"])
        self.assertEqual(ld["entry_count_in_response"], 3)
        self.assertIsNone(out["clusters"][0]["log_delivery_configurations"])
        self.assertEqual(out["detail_incomplete"]["log_delivery_invalid_entry"], 1)

    def test_nested_cap_is_disclosed_without_changing_status(self):
        configs = [{"LogType": "slow-log", "DestinationType": "cloudwatch-logs",
                    "LogFormat": "json", "Status": "active",
                    "DestinationDetails": {"CloudWatchLogsDetails": {"LogGroup": "g%d" % i}}}
                   for i in range(e._MAX_LOG_DELIVERY_DETAILS + 3)]
        out = self.run_list([rg(LogDeliveryConfigurations=configs)])
        ld = out["clusters"][0]["log_delivery"]
        self.assertEqual(ld["total"], e._MAX_LOG_DELIVERY_DETAILS + 3)
        self.assertEqual(ld["returned"], e._MAX_LOG_DELIVERY_DETAILS)
        self.assertTrue(ld["truncated"])
        self.assertEqual(out["clusters"][0]["log_delivery_configurations"],
                         e._MAX_LOG_DELIVERY_DETAILS + 3)
        self.assertEqual(out["detail_truncated"], {"log_delivery_groups": 1})
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["truncated"], {})


class TopologyDetails(Base):
    def test_cluster_mode_disabled_members_keep_raw_roles(self):
        out = self.run_list([rg(NodeGroups=[{
            "NodeGroupId": "0001", "Status": "available", "Slots": "0-16383",
            "PrimaryEndpoint": {"Address": "p.example"},
            "NodeGroupMembers": [member("rg-a-001", role="primary"),
                                 member("rg-a-002", role="replica")]}])])
        entry = out["clusters"][0]
        self.assertEqual((entry["num_node_groups"], entry["num_members"]), (1, 2))
        self.assertEqual(entry["primary_endpoint"], "p.example")
        topo = entry["topology"]
        self.assertEqual(topo["state"], "reported")
        self.assertEqual((topo["node_group_total"], topo["member_total"],
                          topo["members_returned"], topo["truncated"]), (1, 2, 2, False))
        group = topo["node_groups"][0]
        self.assertEqual(set(group), {"node_group_id", "slots", "members_state", "member_total",
                                      "members_returned", "members_truncated", "members"})
        self.assertEqual((group["node_group_id"], group["slots"]), ("0001", "0-16383"))
        self.assertEqual(group["members"], [
            {"cache_cluster_id": "rg-a-001", "cache_node_id": "0001", "role": "primary"},
            {"cache_cluster_id": "rg-a-002", "cache_node_id": "0001", "role": "replica"}])
        dumped = json.dumps(topo)
        self.assertNotIn("example", dumped)
        self.assertNotIn("6379", dumped)

    def test_cluster_mode_enabled_missing_role_is_none_not_guessed(self):
        out = self.run_list([rg(ClusterEnabled=True, NodeGroups=[
            {"NodeGroupId": "0001", "Slots": "0-8191",
             "NodeGroupMembers": [member("rg-a-0001-001"), member("rg-a-0001-002")]},
            {"NodeGroupId": "0002", "Slots": "8192-16383",
             "NodeGroupMembers": [member("rg-a-0002-001")]}])])
        topo = out["clusters"][0]["topology"]
        self.assertEqual(topo["member_total"], 3)
        for group in topo["node_groups"]:
            for m in group["members"]:
                self.assertIsNone(m["role"])
                self.assertEqual(m["unknown_fields"], ["role"])
                self.assertTrue(_MEMBER_KEYS <= set(m))
        self.assertIn("추정하지 않는다", topo["role_note"])

    def test_absent_versus_empty_node_groups(self):
        out = self.run_list([rg("rg-absent"), rg("rg-empty", NodeGroups=[]),
                             rg("rg-nomembers", NodeGroups=[{"NodeGroupId": "0001"}])])
        absent, empty, nomembers = (c["topology"] for c in out["clusters"])
        self.assertEqual(absent["state"], "not_reported")
        self.assertIsNone(absent["node_group_total"])
        self.assertEqual(empty["state"], "empty_in_response")
        self.assertEqual(empty["node_group_total"], 0)
        self.assertIsNone(nomembers["member_total"])
        self.assertEqual(nomembers["node_groups"][0]["members_state"], "not_reported")
        self.assertEqual(nomembers["node_groups"][0]["unknown_fields"], ["slots"])
        self.assertEqual((out["clusters"][0]["num_node_groups"],
                          out["clusters"][0]["num_members"]), (None, None))
        self.assertEqual((out["clusters"][1]["num_node_groups"],
                          out["clusters"][1]["num_members"]), (0, 0))
        self.assertEqual((out["clusters"][2]["num_node_groups"],
                          out["clusters"][2]["num_members"]), (1, None))
        self.assertEqual(out["detail_incomplete"]["topology_not_reported"], 1)
        self.assertEqual(out["detail_incomplete"]["node_group_members_not_reported"], 1)

    def test_node_group_cap_keeps_exact_totals(self):
        groups = [{"NodeGroupId": "%04d" % i, "Slots": str(i),
                   "NodeGroupMembers": [member("c-%d" % i)]}
                  for i in range(e._MAX_NODE_GROUP_DETAILS + 5)]
        out = self.run_list([rg(NodeGroups=groups)])
        entry = out["clusters"][0]
        topo = entry["topology"]
        self.assertEqual(entry["num_node_groups"], e._MAX_NODE_GROUP_DETAILS + 5)
        self.assertEqual(topo["node_group_total"], e._MAX_NODE_GROUP_DETAILS + 5)
        self.assertEqual(topo["node_groups_returned"], e._MAX_NODE_GROUP_DETAILS)
        self.assertEqual(topo["member_total"], e._MAX_NODE_GROUP_DETAILS + 5)
        self.assertEqual(topo["truncation_reasons"], ["node_group_limit"])
        self.assertEqual(out["detail_truncated"], {"topology_groups": 1})
        self.assertEqual(out["status"], "ok")

    def test_member_caps_per_group_and_per_call(self):
        per_rg = e._MAX_MEMBER_DETAILS_PER_RG
        big = rg("rg-big", NodeGroups=[{"NodeGroupId": "0001",
                                        "NodeGroupMembers": [member("m-%d" % i)
                                                             for i in range(per_rg + 4)]}])
        out = self.run_list([big])
        topo = out["clusters"][0]["topology"]
        self.assertEqual((topo["member_total"], topo["members_returned"]), (per_rg + 4, per_rg))
        self.assertTrue(topo["node_groups"][0]["members_truncated"])
        self.assertEqual(topo["truncation_reasons"], ["members_per_replication_group_limit"])

        full_groups = e._MAX_MEMBER_DETAILS_TOTAL // per_rg
        groups = [rg("rg-%d" % n, NodeGroups=[{"NodeGroupId": "0001", "NodeGroupMembers": [
            member("rg-%d-%d" % (n, i)) for i in range(per_rg)]}]) for n in range(full_groups + 1)]
        out = self.run_list(groups)
        returned = sum(c["topology"]["members_returned"] for c in out["clusters"])
        self.assertEqual(returned, e._MAX_MEMBER_DETAILS_TOTAL)
        last = out["clusters"][-1]["topology"]
        self.assertEqual(last["members_returned"], 0)
        self.assertEqual(last["member_total"], per_rg)
        self.assertEqual(last["truncation_reasons"], ["members_per_call_limit"])
        self.assertEqual(out["clusters"][-1]["num_members"], per_rg)
        self.assertEqual(out["detail_truncated"], {"topology_groups": 1})

    def test_oversize_identifiers_are_dropped_but_slots_prefix_kept(self):
        out = self.run_list([rg(NodeGroups=[{
            "NodeGroupId": "0001", "Slots": "1," * 400,
            "NodeGroupMembers": [member("x" * 300, node_id=1)]}])])
        group = out["clusters"][0]["topology"]["node_groups"][0]
        self.assertEqual(len(group["slots"]), e._MAX_DETAIL_TEXT)
        self.assertEqual(group["oversize_fields"], ["slots"])
        m = group["members"][0]
        self.assertIsNone(m["cache_cluster_id"])
        self.assertEqual(m["oversize_fields"], ["cache_cluster_id"])
        self.assertIsNone(m["cache_node_id"])
        self.assertEqual(m["invalid_fields"], ["cache_node_id"])


class MalformedShapesDoNotDropTheList(Base):
    """형태 이상은 해당 그룹의 개수만 None 으로 비우고, 같은 페이지의 다른 그룹을 잃지 않는다."""

    def normal(self, rg_id):
        return rg(rg_id, LogDeliveryConfigurations=[{"LogType": "slow-log"}],
                  NodeGroups=[{"NodeGroupId": "0001",
                               "PrimaryEndpoint": {"Address": "p.%s" % rg_id},
                               "NodeGroupMembers": [member(rg_id + "-001", role="primary")]}])

    def test_each_malformed_shape_keeps_other_groups(self):
        cases = {
            "log-none": ({"LogDeliveryConfigurations": None}, "log_delivery_invalid_shape"),
            "log-str": ({"LogDeliveryConfigurations": "x"}, "log_delivery_invalid_shape"),
            "log-items": ({"LogDeliveryConfigurations": [None, "x"]},
                          "log_delivery_invalid_entry"),
            "ng-none": ({"NodeGroups": None}, "topology_invalid_shape"),
            "ng-str": ({"NodeGroups": "x"}, "topology_invalid_shape"),
            "ng-items": ({"NodeGroups": ["a"]}, "node_group_invalid_entry"),
            "members-none": ({"NodeGroups": [{"NodeGroupId": "0001", "NodeGroupMembers": None}]},
                             "node_group_members_invalid_shape"),
            "member-none": ({"NodeGroups": [{"NodeGroupId": "0001",
                                             "NodeGroupMembers": [None]}]},
                            "member_invalid_entry"),
        }
        for name, (fields, reason) in cases.items():
            with self.subTest(name):
                bad = self.normal("rg-bad")
                bad.update(fields)
                out = self.run_list([self.normal("rg-a"), bad, self.normal("rg-b")])
                self.assertEqual(out["errors"], {})
                self.assertEqual(out["status"], "ok")
                self.assertEqual(out["count"], 3)
                good_a, broken, good_b = out["clusters"]
                for good in (good_a, good_b):
                    self.assertEqual((good["log_delivery_configurations"],
                                      good["num_node_groups"], good["num_members"]), (1, 1, 1))
                    self.assertEqual(good["primary_endpoint"], "p." + good["replication_group_id"])
                self.assertEqual(out["detail_incomplete"], {reason: 1})
                self.assertEqual(out["detail_truncated"], {})
                if reason.startswith("log_delivery"):
                    self.assertIsNone(broken["log_delivery_configurations"])
                    self.assertEqual((broken["num_node_groups"], broken["num_members"]), (1, 1))
                else:
                    self.assertEqual(broken["log_delivery_configurations"], 1)
                    self.assertIsNone(broken["num_members"])
                    self.assertIsNotNone(broken["topology"]["state"])

    def test_invalid_member_is_not_counted_as_normal(self):
        bad = rg(NodeGroups=[{"NodeGroupId": "0001",
                              "NodeGroupMembers": [member("ok-001", role="primary"), None]}])
        entry = self.run_list([bad])["clusters"][0]
        self.assertIsNone(entry["num_members"])
        self.assertEqual(entry["num_node_groups"], 1)
        group = entry["topology"]["node_groups"][0]
        self.assertIsNone(group["member_total"])
        self.assertEqual(group["members"][1], {"invalid_entry": True})
        self.assertEqual(entry["topology"]["incomplete_reasons"], ["member_invalid_entry"])

    def test_unusable_primary_endpoint_is_empty_not_raised(self):
        for groups in (["a"], [{"PrimaryEndpoint": None}], [{"PrimaryEndpoint": {"Address": 5}}]):
            with self.subTest(groups=groups):
                out = self.run_list([rg(NodeGroups=groups)])
                self.assertEqual(out["errors"], {})
                self.assertEqual(out["clusters"][0]["primary_endpoint"], "")


class ContractPreserved(Base):
    def test_signature_matches_registry_manifest(self):
        params = list(inspect.signature(e.list_elasticache_clusters).parameters)
        self.assertEqual(params, ["include_standalone", "include_serverless"])
        with open(_MANIFEST_PATH, encoding="utf-8") as fh:
            text = fh.read()
        manifest = json.loads(text)

        def walk(node):
            if isinstance(node, dict):
                if node.get("name") == "valkey_redis.list_elasticache_clusters":
                    yield node
                for v in node.values():
                    yield from walk(v)
            elif isinstance(node, list):
                for v in node:
                    yield from walk(v)

        entries = list(walk(manifest))
        self.assertEqual(len(entries), 1)
        self.assertEqual([p["name"] for p in entries[0]["parameters"]], params)

    def test_existing_top_level_and_cluster_keys_kept(self):
        out = self.run_list([rg()])
        for key in ("clusters", "count", "cache_clusters", "cache_cluster_count",
                    "serverless_caches", "serverless_count", "status", "errors", "truncated",
                    "pages_scanned", "observation"):
            self.assertIn(key, out)
        for key in ("num_node_groups", "num_members", "log_delivery_configurations",
                    "primary_endpoint"):
            self.assertIn(key, out["clusters"][0])
        self.assertEqual(out["observation"]["limit_per_kind"], e._MAX_LIST_ITEMS)


if __name__ == "__main__":
    unittest.main()
