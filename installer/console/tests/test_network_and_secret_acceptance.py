"""Regression cases from fresh-VPC and existing Secrets Manager deployments."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[2]

NON_STRING_VALUE = 1      # 문자열이 아닌 암호 값
EMPTY_VALUE = ""


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


network = load("configure-network")
secrets = load("secret-password")


class SecretTests(unittest.TestCase):
    def test_password_object_and_plain_value_keep_special_characters(self):
        for value in ["a:b # c$!\\\"'\nend", "1234", "true", "[1,2]"]:
            self.assertEqual(secrets.password(value), value)
            self.assertEqual(secrets.password(json.dumps({"username": "exporter", "password": value})), value)

    def test_bad_object_fails_without_revealing_other_fields(self):
        for value in [{"username": "private-name"}, {"password": NON_STRING_VALUE}, {"password": EMPTY_VALUE}]:
            with self.assertRaisesRegex(ValueError, "password") as raised:
                secrets.password(json.dumps(value))
            self.assertNotIn("private-name", str(raised.exception))


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.ec2 = Mock()
        self.session = Mock()
        sts, eks = Mock(), Mock()
        sts.get_caller_identity.return_value = {"Account": "123456789012"}
        eks.describe_cluster.return_value = {"cluster": {"resourcesVpcConfig": {
            "vpcId": "vpc-hub", "clusterSecurityGroupId": "sg-node"}}}
        self.rds_pages = {"describe_db_instances": [{"DBInstances": []}], "describe_db_clusters": [{"DBClusters": []}]}
        rds, cache = Mock(), Mock()
        rds.get_paginator.side_effect = lambda name: Mock(paginate=lambda **args: self.rds_pages[name])
        cache.get_paginator.side_effect = lambda name: Mock(paginate=lambda **args: [{"CacheClusters": []}])
        self.session.client.side_effect = {"sts": sts, "eks": eks, "ec2": self.ec2,
                                           "rds": rds, "elasticache": cache}.__getitem__
        self.config = {"aws_account_id": "123456789012", "project_name": "test",
                       "eks": {"cluster_name": "test"}, "network": {
                           "create_vpc_peering": True, "db_vpc_ids": ["vpc-db"],
                           "db_security_group_ids": ["sg-db"]},
                       "databases": {"aurora_mysql": [{"port": 3306}]}}
        self.connections = []
        self.tables = {"vpc-hub": {"RouteTableId": "rtb-hub", "Routes": []},
                       "vpc-db": {"RouteTableId": "rtb-db", "Routes": []}}
        self.ec2.describe_vpcs.return_value = {"Vpcs": [
            {"VpcId": "vpc-hub", "CidrBlock": "10.1.0.0/16", "OwnerId": "123456789012"},
            {"VpcId": "vpc-db", "CidrBlock": "10.2.0.0/16", "OwnerId": "123456789012"}]}

        def paginate(name, **args):
            if name == "describe_vpc_peering_connections":
                return [{"VpcPeeringConnections": self.connections}]
            return [{"RouteTables": [self.tables[args["Filters"][0]["Values"][0]]]}]

        self.ec2.get_paginator.side_effect = lambda name: Mock(paginate=lambda **args: paginate(name, **args))
        self.ec2.create_vpc_peering_connection.side_effect = self.create_peer
        self.ec2.accept_vpc_peering_connection.side_effect = lambda **args: self.connections[0]["Status"].update(Code="active")
        self.ec2.describe_vpc_peering_connections.side_effect = lambda **args: {"VpcPeeringConnections": self.connections}
        self.ec2.create_route.side_effect = self.create_route
        self.ec2.authorize_security_group_ingress.side_effect = self.authorize
        self.ingress = False

    def create_peer(self, **args):
        peer = {"VpcPeeringConnectionId": "pcx-test", "Status": {"Code": "pending-acceptance"},
                "RequesterVpcInfo": {"VpcId": "vpc-hub"}, "AccepterVpcInfo": {"VpcId": "vpc-db"}}
        self.connections.append(peer)
        return {"VpcPeeringConnection": peer}

    def create_route(self, **args):
        table_id = args.pop("RouteTableId")
        table = next(t for t in self.tables.values() if t["RouteTableId"] == table_id)
        table["Routes"].append({**args, "State": "active"})
        return {"Return": True}

    def authorize(self, **args):
        self.assertEqual(self.connections[0]["Status"]["Code"], "active")
        self.assertTrue(all(t["Routes"] for t in self.tables.values()))
        if self.ingress:
            raise ClientError({"Error": {"Code": "InvalidPermission.Duplicate"}}, "AuthorizeSecurityGroupIngress")
        self.ingress = True
        return {"SecurityGroupRules": [{"SecurityGroupRuleId": "sgr-owned"}]}

    def test_fresh_network_is_connected_before_sg_and_rerun_reuses_it(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            network.configure(self.session, self.config, state)
            network.configure(self.session, self.config, state)
            self.assertEqual(self.ec2.create_vpc_peering_connection.call_count, 1)
            self.assertEqual(self.ec2.create_route.call_count, 2)
            self.assertEqual((state / "sg-rules-created").read_text(), "sg-db|sgr-owned\n")
            self.assertEqual(len((state / "routes-created").read_text().splitlines()), 2)

    def test_group_gets_only_the_ports_of_its_own_databases(self):
        # A SQL Server group must not receive the MySQL port just because MySQL is monitored.
        self.config["network"].update(create_vpc_peering=False, db_security_group_ids=["sg-db", "sg-other"])
        self.rds_pages["describe_db_instances"] = [{"DBInstances": [
            {"VpcSecurityGroups": [{"VpcSecurityGroupId": "sg-db"}], "Endpoint": {"Port": 1433}}]}]
        opened = []
        self.ec2.authorize_security_group_ingress.side_effect = lambda **args: opened.append(
            (args["GroupId"], args["IpPermissions"][0]["FromPort"])) or {"SecurityGroupRules": []}
        with tempfile.TemporaryDirectory() as directory:
            network.configure(self.session, self.config, Path(directory))
        # sg-db hosts a 1433 database; sg-other hosts nothing we can see, so it keeps the configured port.
        self.assertEqual(opened, [("sg-db", 1433), ("sg-other", 3306)])

    def test_conflicting_route_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            table = {"RouteTableId": "rtb-hub", "Routes": [
                {"DestinationCidrBlock": "10.2.0.0/16", "GatewayId": "vgw-other"}]}
            with self.assertRaisesRegex(ValueError, "다른 연결"):
                network.ensure_route(self.ec2, table, "10.2.0.0/16", "pcx-test", Path(directory))
            self.ec2.create_route.assert_not_called()

    def test_initiating_peer_is_accepted_when_it_becomes_pending(self):
        def create(**args):
            result = self.create_peer(**args)
            result["VpcPeeringConnection"]["Status"]["Code"] = "initiating-request"
            return result

        def describe(**args):
            peer = self.connections[0]
            if peer["Status"]["Code"] == "initiating-request":
                peer["Status"]["Code"] = "pending-acceptance"
            return {"VpcPeeringConnections": self.connections}

        self.ec2.create_vpc_peering_connection.side_effect = create
        self.ec2.describe_vpc_peering_connections.side_effect = describe
        with tempfile.TemporaryDirectory() as directory, patch.object(network.time, "sleep"):
            network.configure(self.session, self.config, Path(directory))
        self.ec2.accept_vpc_peering_connection.assert_called_once_with(VpcPeeringConnectionId="pcx-test")
        self.assertTrue(self.ingress)

    def test_permission_failure_is_not_reported_complete(self):
        self.ec2.authorize_security_group_ingress.side_effect = ClientError(
            {"Error": {"Code": "UnauthorizedOperation"}}, "AuthorizeSecurityGroupIngress")
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ClientError):
            network.configure(self.session, self.config, Path(directory))
