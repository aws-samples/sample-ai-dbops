"""Cache selection must populate the DB access rules just like RDS selection."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
from botocore.exceptions import ClientError
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import inventory


class IdentityCenterInventoryTests(unittest.TestCase):
    def test_no_instance_is_different_from_access_denied(self):
        session = Mock()
        session.client.return_value.list_instances.return_value = {"Instances": []}
        self.assertEqual(inventory.identity_center_groups(session), {"enabled": False, "groups": []})
        session.client.return_value.list_instances.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "ListInstances")
        result = inventory.identity_center_groups(session)
        self.assertIsNone(result["enabled"])
        self.assertIn("AccessDeniedException", result["error"])

    def test_group_lookup_failure_is_not_an_empty_directory(self):
        session = Mock()
        session.client.return_value.list_instances.return_value = {"Instances": [{"IdentityStoreId": "d-test"}]}
        session.client.return_value.get_paginator.return_value.paginate.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "ListGroups")
        result = inventory.identity_center_groups(session)
        self.assertTrue(result["enabled"])
        self.assertIn("ListGroups", result["error"])


class CacheInventoryTests(unittest.TestCase):
    def test_replication_group_collects_member_security_groups(self):
        responses = {
            "describe_db_clusters": {"DBClusters": []},
            "describe_db_instances": {"DBInstances": []},
            "list_tables": {"TableNames": []},
            "describe_cache_clusters": {"CacheClusters": [
                {"CacheClusterId": "cache-1", "EngineVersion": "8.2",
                 "SecurityGroups": [{"SecurityGroupId": "sg-cache"}]},
                {"CacheClusterId": "cache-2", "EngineVersion": "8.2",
                 "SecurityGroups": [{"SecurityGroupId": "sg-cache"}, {"SecurityGroupId": "sg-extra"}]}]},
            "describe_replication_groups": {"ReplicationGroups": [
                {"ReplicationGroupId": "cache", "MemberClusters": ["cache-1", "cache-2"],
                 "ClusterEnabled": True, "ConfigurationEndpoint": {"Address": "cache.example", "Port": 6379},
                 "TransitEncryptionEnabled": True, "AuthTokenEnabled": False, "Status": "available"}]},
        }
        session = Mock()
        session.client.return_value.get_paginator.side_effect = lambda op: Mock(
            paginate=Mock(return_value=[responses[op]]))
        result = inventory.databases(session)
        self.assertEqual(result["errors"], [])
        cache = result["databases"][0]
        self.assertEqual(cache["vpc_security_groups"], ["sg-cache", "sg-extra"])
        self.assertEqual(cache["engine_version"], "8.2")
        self.assertEqual(cache["endpoint"], "cache.example")
        self.assertTrue(cache["tls"])


class EksOptionsTests(unittest.TestCase):
    def session(self, *, denied=False):
        eks, ec2 = Mock(), Mock()
        eks.get_paginator.return_value.paginate.return_value = [
            {"clusterVersions": [
                {"clusterVersion": "1.37", "versionStatus": "STANDARD_SUPPORT", "defaultVersion": True},
                {"clusterVersion": "1.32", "versionStatus": "EXTENDED_SUPPORT"}]},
            {"clusterVersions": [{"clusterVersion": "1.30", "versionStatus": "UNSUPPORTED"}]},
        ]
        ec2.describe_subnets.return_value = {"Subnets": [
            {"SubnetId": "subnet-a", "VpcId": "vpc-1", "AvailabilityZone": "region-a"},
            {"SubnetId": "subnet-b", "VpcId": "vpc-1", "AvailabilityZone": "region-b"},
        ]}
        def instance(name, cpu=2, memory=8192):
            return {"InstanceType": name, "VCpuInfo": {"DefaultVCpus": cpu}, "MemoryInfo": {"SizeInMiB": memory}}
        responses = {
            "describe_instance_types": [{"InstanceTypes": [
                instance("m5.large"), instance("m6i.large"), instance("t3.small", memory=2048)]}],
            "describe_instance_type_offerings": [
                {"InstanceTypeOfferings": [{"InstanceType": "m5.large", "Location": "region-a"},
                                          {"InstanceType": "m6i.large", "Location": "region-a"}]},
                {"InstanceTypeOfferings": [{"InstanceType": "m5.large", "Location": "region-b"}]},
            ],
        }
        ec2.get_paginator.side_effect = lambda op: Mock(paginate=Mock(return_value=responses[op]))
        if denied:
            ec2.describe_subnets.side_effect = ClientError(
                {"Error": {"Code": "UnauthorizedOperation", "Message": "denied"}}, "DescribeSubnets")
        s = Mock(region_name="test-region")
        s.client.side_effect = lambda service, **kw: {"eks": eks, "ec2": ec2}[service]
        return s

    def test_paginated_az_intersection_and_supported_versions(self):
        result = inventory.eks_options(self.session(), ["subnet-a", "subnet-b"], "vpc-1")
        self.assertEqual([v["version"] for v in result["versions"]], ["1.37", "1.32"])
        self.assertTrue(result["versions"][0]["default"])
        self.assertEqual([t["type"] for t in result["instance_types"]], ["m5.large"])
        self.assertEqual(result["instance_types"][0]["memory_gib"], 8)
        self.assertEqual(result["availability_zones"], ["region-a", "region-b"])

    def test_region_choices_before_subnet_selection(self):
        result = inventory.eks_options(self.session())
        self.assertEqual([t["type"] for t in result["instance_types"]], ["m5.large", "m6i.large"])
        self.assertEqual(result["availability_zones"], [])

    def test_wrong_vpc_and_denied_queries_fail_instead_of_empty_success(self):
        with self.assertRaises(ValueError):
            inventory.eks_options(self.session(), ["subnet-a", "subnet-b"], "vpc-other")
        with self.assertRaises(ClientError):
            inventory.eks_options(self.session(denied=True), ["subnet-a", "subnet-b"], "vpc-1")

    def test_stale_values_and_single_az_cannot_pass_creation_validation(self):
        result = inventory.eks_options(self.session(), ["subnet-a", "subnet-b"], "vpc-1")
        draft = {"eks": {"version": "1.37", "node_instance_type": "m5.large"}}
        self.assertEqual(inventory.validate_eks_options(draft, result), [])
        draft["eks"].update(version="9.99", node_instance_type="m6i.large")
        result["availability_zones"] = ["region-a"]
        self.assertEqual({e["field"] for e in inventory.validate_eks_options(draft, result)},
                         {"eks.version", "eks.node_instance_type", "eks.subnet_ids"})
