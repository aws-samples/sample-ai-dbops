"""Standalone CF contracts and real no-AWS/no-EKS web startup."""
import functools
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch


def _popen(argv, **kwargs):
    """Start argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


class _InMemorySourceLoader(importlib.abc.InspectLoader):
    """Loads a module from source text compiled exactly as compile(source, filename, "exec")."""

    def __init__(self, source, filename):
        self._source, self._filename = source, filename

    def get_source(self, fullname):
        return self._source

    def get_code(self, fullname):
        return compile(self._source, self._filename, "exec")


def _load_source_module(name, source, filename):
    """Run fixed fixture/rendered source as a fresh module and return it (importlib, not exec())."""
    loader = _InMemorySourceLoader(source, filename)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("standalone_quick_create", HERE / "render-quick-create.py")
quick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(quick)


class TemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = quick.build()

    def test_standalone_defaults_do_not_require_exports_or_eks(self):
        body = json.dumps(self.template)
        self.assertNotIn("Fn::ImportValue", body)
        self.assertEqual(self.template["Parameters"]["NetworkMode"]["Default"], "New")
        self.assertEqual(self.template["Parameters"]["EksClusterName"]["Default"], "")
        self.assertEqual(self.template["Resources"]["MetricsAccessEntry"]["Condition"], "MetricsSelected")
        self.assertEqual(self.template["Conditions"]["MetricsSelected"], {"Fn::And": [
            {"Fn::Not": [{"Fn::Equals": [{"Ref": "EksClusterName"}, ""]}]},
            {"Fn::Equals": [{"Ref": "EksAccessEntry"}, "Create"]}]})
        # A cluster made by this console's wizard already has the console role's access entry.
        self.assertEqual(self.template["Parameters"]["EksAccessEntry"]["Default"], "Create")
        self.assertEqual(self.template["Parameters"]["EksAccessEntry"]["AllowedValues"], ["Create", "Existing"])
        self.assertFalse(any(x["Type"] == "AWS::EKS::Cluster" for x in self.template["Resources"].values()))
        self.assertEqual(self.template["Parameters"]["CentralOptionsJson"]["Default"], "[]")
        self.assertEqual(self.template["Parameters"]["MetricsSourceJson"]["Default"], "{}")

    def test_default_admin_requires_explicit_trusted_viewer_network(self):
        parameter = self.template["Parameters"]["AllowedCidrs"]
        self.assertNotIn("Default", parameter)
        pattern = parameter["AllowedPattern"]
        self.assertIsNotNone(re.fullmatch(pattern, "203.0.113.10/32"))
        self.assertIsNotNone(re.fullmatch(pattern, "203.0.113.0/24"))
        for invalid in ("", "0.0.0.0/0", "999.0.0.1/32", "203.0.113.10/33"):
            self.assertIsNone(re.fullmatch(pattern, invalid))

    def test_default_admin_uses_only_a_hidden_policy_compliant_password_parameter(self):
        parameters = self.template["Parameters"]
        self.assertIs(parameters["AdminPassword"]["NoEcho"], True)
        self.assertNotIn("Default", parameters["AdminPassword"])
        self.assertFalse([name for name in parameters if "Sdk" in name])
        first_group = self.template["Metadata"]["AWS::CloudFormation::Interface"]["ParameterGroups"][0]
        self.assertEqual(first_group["Parameters"][:3], ["EnvName", "AdminEmail", "AdminPassword"])
        listed = [name for group in self.template["Metadata"]["AWS::CloudFormation::Interface"]["ParameterGroups"]
                  for name in group["Parameters"]]
        self.assertEqual(sorted(listed), sorted(parameters))
        self.assertNotIn("ALLOW_ADMIN_USER_PASSWORD_AUTH",
                         self.template["Resources"]["UserPoolClient"]["Properties"]["ExplicitAuthFlows"])
        self.assertNotIn("AdminPassword", json.dumps(self.template["Outputs"]))

    def test_existing_template_is_not_mutated_and_render_matches_source(self):
        before = (HERE / "console-host.json").read_bytes()
        self.assertEqual(quick.build(), self.template)
        self.assertEqual((HERE / "console-host.json").read_bytes(), before)
        self.assertEqual(json.loads((HERE / "quick-create.json").read_text()), self.template)
        # Release defaults add a URL and checksum after rendering. Reserve room.
        published = json.loads(json.dumps(self.template))
        published["Parameters"]["ArtifactUrl"]["Default"] = "https://" + "r" * 50 + ".cloudfront.net/releases/" + "f" * 64 + "/unified-console.tgz"
        published["Parameters"]["ArtifactSha256"]["Default"] = "f" * 64
        self.assertLessEqual(len(json.dumps(published, ensure_ascii=False, separators=(",", ":")).encode()), 1_048_576)

    def test_shared_network_survives_and_existing_inputs_are_checked(self):
        for name, resource in self.template["Resources"].items():
            if resource.get("Condition") == "CreateNetwork":
                with self.subTest(name=name):
                    self.assertEqual(resource["DeletionPolicy"], "RetainExceptOnCreate")
                    self.assertEqual(resource["UpdateReplacePolicy"], "Retain")
        self.assertIn("ExistingNetworkInputs", self.template["Rules"])
        self.assertEqual(self.template["Resources"]["OriginNetwork"]["Properties"]["VpcId"],
                         quick.selected("Vpc", "ExistingVpcId"))
        self.assertEqual(self.template["Resources"]["ConsoleInstance"]["Properties"]["ImageId"],
                         quick.get("PinnedHostImage", "ImageId"))
        self.assertIn("OriginNetwork", self.template["Resources"]["ConsoleInstance"]["DependsOn"])
        self.assertEqual(self.template["Resources"]["OriginNetwork"]["Properties"]["NetworkMode"], {"Ref": "NetworkMode"})
        self.assertEqual(self.template["Resources"]["OriginNetwork"]["Properties"]["ConsoleEnvName"], {"Ref": "EnvName"})
        self.assertFalse(self.template["Resources"]["ConsoleInstance"]["Properties"]["NetworkInterfaces"][0]["AssociatePublicIpAddress"])

    def test_new_host_waits_for_egress_routes_and_existing_has_no_new_network_dependency(self):
        resources = self.template["Resources"]
        condition, new, existing = resources["OriginNetwork"]["Properties"]["NetworkReady"]["Fn::If"]
        self.assertEqual(condition, "CreateNetwork")
        self.assertEqual(existing, {"Ref": "ExistingVpcId"})
        dependencies = {item["Ref"] for item in new["Fn::Join"][1]}
        self.assertEqual(dependencies, {
            "GatewayAttachment", "PrivateDefaultRoute", "PublicDefaultRoute",
            "PublicRouteAssociation", "PrivateRouteAssociation1", "PrivateRouteAssociation2",
        })
        self.assertEqual(resources["PrivateDefaultRoute"]["Properties"]["NatGatewayId"], {"Ref": "NatGateway"})
        self.assertTrue(all(resources[name].get("Condition") == "CreateNetwork" for name in dependencies))
        self.assertIn("OriginNetwork", resources["ConsoleInstance"]["DependsOn"])
        self.assertFalse(any(resources[name].get("Condition") == "CreateNetwork"
                             for name in resources["ConsoleInstance"]["DependsOn"]))

    def test_private_cache_and_update_use_same_verified_release(self):
        resources = self.template["Resources"]
        bucket = resources["ConsoleArtifactBucket"]
        self.assertEqual(bucket["DeletionPolicy"], "Retain")
        self.assertTrue(all(bucket["Properties"]["PublicAccessBlockConfiguration"].values()))
        self.assertEqual(bucket["Properties"]["VersioningConfiguration"]["Status"], "Enabled")
        activation = resources["ActivateRelease"]
        self.assertEqual(activation["DependsOn"], ["ConsoleReady"])
        self.assertEqual(activation["Properties"]["Targets"],
                         [{"Key": "InstanceIds", "Values": [{"Ref": "ConsoleInstance"}]}])
        self.assertEqual(activation["Properties"]["WaitForSuccessTimeoutSeconds"], 1200)
        script, markers = activation["Properties"]["Parameters"]["commands"][0]["Fn::Sub"]
        self.assertEqual(markers, {"ConfigRevision": {"Fn::Base64": {"Fn::GetAtt": ["WebConfigParam", "Value"]}}})
        self.assertIn("CONFIG_REVISION='${ConfigRevision}'", script)
        self.assertIn(quick.cache_release_script(), script)
        self.assertLess(script.index("sha256sum --check"), script.index(".put_object("))
        self.assertLess(script.index(".put_object("), script.index("/host/updater.py"))
        config, variables = resources["WebConfigParam"]["Properties"]["Value"]["Fn::Sub"]
        self.assertIn('"code_key":"unified-console/${ArtifactSha256}.tgz"', config)
        self.assertEqual(variables["Bucket"], {"Ref": "ConsoleArtifactBucket"})
        self.assertIn('"private_subnet_ids":["${HostSubnet1}","${HostSubnet2}"]', config)

    def test_bootstrap_signals_before_distribution_config_and_readiness_is_separate(self):
        resources = self.template["Resources"]
        script = resources["ConsoleInstance"]["Properties"]["UserData"]["Fn::Base64"]["Fn::Sub"]
        self.assertLess(script.index("--resource ConsoleInstance --region", script.index("# kubectl")),
                        script.index("/host/prepare.py"))
        self.assertLess(script.index("/host/prepare.py"), script.index("ready=1"))
        self.assertIn(quick.readiness_script(), script)
        self.assertEqual(resources["ConsoleReady"]["DependsOn"], ["WebConfigParam"])
        self.assertNotIn("StateMachineArn", quick.readiness_script())
        self.assertNotIn("describe_cluster", quick.readiness_script())
        self.assertNotIn("set -x", script)
        result = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bootstrap_installs_pinned_mysql_batch_client_after_extracting_release(self):
        script = self.template["Resources"]["ConsoleInstance"]["Properties"]["UserData"]["Fn::Base64"]["Fn::Sub"]
        self.assertNotIn("mariadb105", script)
        archive = "tar -xzf \"$RELEASE_FILE\" -C /opt/dbops-unified/app --no-same-owner"
        prepare = "/opt/dbops-runtime/bin/python /opt/dbops-unified/app/unified-console/host/prepare.py"
        self.assertLess(script.index(archive), script.index(prepare))
        self.assertNotIn("install-mysql-client.py", script)
        self.assertIn("install-mysql-client.py", (HERE / "prepare.py").read_text())
        self.assertNotIn("sed '1{/^#!/d}'", script)

    def test_bootstrap_installs_runtime_and_tools_readable_by_the_service_user(self):
        script = self.template["Resources"]["ConsoleInstance"]["Properties"]["UserData"]["Fn::Base64"]["Fn::Sub"]
        script = script if isinstance(script, str) else script[0]
        private_log = script.index("exec > /var/log/dbops-unified-bootstrap.log")
        self.assertLess(script.index("umask 077"), private_log)
        restored = script.index("umask 022")
        self.assertLess(private_log, restored)
        # A root-only venv or helm binary makes the dbops service fail with 203/EXEC.
        for installed in ("dnf install", "python3.11 -m venv /opt/dbops-runtime", "get-helm.sh", "prepare.py"):
            self.assertLess(restored, script.index(installed), installed)
        self.assertEqual(script.count("umask "), 2)

    def test_stack_deletion_is_not_blocked_by_the_retained_host(self):
        resources = self.template["Resources"]
        self.assertEqual(resources["ConsoleInstance"]["DeletionPolicy"], "Retain")
        groups = resources["ConsoleInstance"]["Properties"]["NetworkInterfaces"][0]["GroupSet"]
        self.assertEqual(groups, [{"Ref": "ConsoleSecurityGroup"}])
        # A group still attached to the retained host, or referenced by its rule, cannot be deleted.
        for name in ("ConsoleSecurityGroup", "NlbSecurityGroup"):
            self.assertEqual(resources[name]["DeletionPolicy"], "Retain", name)
            self.assertEqual(resources[name]["UpdateReplacePolicy"], "Retain", name)
        self.assertEqual(resources["ConsoleSecurityGroup"]["Properties"]["SecurityGroupIngress"][0]["SourceSecurityGroupId"],
                         {"Ref": "NlbSecurityGroup"})

    def test_unrecognized_new_import_fails_instead_of_leaking_dependency(self):
        with self.assertRaisesRegex(ValueError, "Unexpected external stack dependency"):
            quick.replace_imports({"Fn::ImportValue": {"Fn::Sub": "${EnvName}-Unexpected"}})


class LookupTests(unittest.TestCase):
    NETWORK = {"VpcId": "vpc-12345678", "Subnet1": "subnet-12345678", "Subnet2": "subnet-87654321",
               "NetworkMode": "Existing", "ConsoleEnvName": "fixture"}

    def run_lookup(self, event, *, subnets=None):
        calls, sent = [], []
        class EC2:
            def describe_subnets(self, **kwargs):
                calls.append(("subnets", kwargs))
                return {"Subnets": subnets or [
                    {"VpcId": "vpc-12345678", "AvailabilityZone": "zone-a"},
                    {"VpcId": "vpc-12345678", "AvailabilityZone": "zone-b"},
                ]}
            def describe_vpcs(self, **kwargs):
                calls.append(("vpcs", kwargs))
                return {"Vpcs": [{"CidrBlock": "172.20.0.0/16"}]}
        class SSM:
            def get_parameter(self, **kwargs):
                calls.append(("ami", kwargs))
                return {"Parameter": {"Value": "ami-12345678"}}
        fake_boto = types.SimpleNamespace(client=lambda name, **kw: EC2() if name == "ec2" else SSM())
        response = types.SimpleNamespace(SUCCESS="SUCCESS", FAILED="FAILED",
            send=lambda *args, **kwargs: sent.append((args, kwargs)))
        source = quick.build()["Resources"]["NetworkLookup"]["Properties"]["Code"]["ZipFile"]
        with patch.dict(sys.modules, {"boto3": fake_boto, "cfnresponse": response}):
            namespace = vars(_load_source_module("network_lookup_rendered", source, "network-lookup"))
            namespace["handler"](event, object())
        return sent[0], calls

    def test_existing_network_cidr_is_resolved_instead_of_new_vpc_default(self):
        response, calls = self.run_lookup({
            "RequestType": "Create", "ResourceType": "Custom::InstallerNetwork",
            "ResourceProperties": {"VpcId": "vpc-12345678", "Subnet1": "subnet-12345678", "Subnet2": "subnet-87654321"},
        })
        self.assertEqual(response[0][2:4], ("SUCCESS", {"Ready": True, "VpcCidr": "172.20.0.0/16"}))
        self.assertEqual([name for name, _ in calls], ["subnets", "vpcs"])

    def test_mismatched_vpc_and_same_az_are_rejected(self):
        for subnets in (
            [{"VpcId": "vpc-other", "AvailabilityZone": "zone-a"}, {"VpcId": "vpc-12345678", "AvailabilityZone": "zone-b"}],
            [{"VpcId": "vpc-12345678", "AvailabilityZone": "zone-a"}] * 2,
        ):
            with self.subTest(subnets=subnets):
                response, _ = self.run_lookup({
                    "RequestType": "Create", "ResourceType": "Custom::InstallerNetwork",
                    "ResourceProperties": {"VpcId": "vpc-12345678", "Subnet1": "subnet-12345678", "Subnet2": "subnet-87654321"},
                }, subnets=subnets)
                self.assertEqual(response[0][2], "FAILED")

    def test_network_identity_changes_fail_before_ec2_calls(self):
        created, _ = self.run_lookup({
            "RequestType": "Create", "ResourceType": "Custom::InstallerNetwork",
            "ResourceProperties": dict(self.NETWORK),
        })
        initial_id = created[0][4]
        for key, value in (("VpcId", "vpc-87654321"), ("Subnet1", "subnet-11111111"),
                           ("Subnet2", "subnet-22222222"), ("NetworkMode", "New"),
                           ("ConsoleEnvName", "relocated")):
            with self.subTest(field=key):
                changed = {**self.NETWORK, key: value}
                response, calls = self.run_lookup({
                    "RequestType": "Update", "ResourceType": "Custom::InstallerNetwork",
                    "PhysicalResourceId": initial_id, "ResourceProperties": changed,
                    "OldResourceProperties": dict(self.NETWORK),
                })
                self.assertEqual(response[0][2], "FAILED")
                self.assertEqual(response[0][4], initial_id)
                self.assertIn("cannot change", response[1]["reason"])
                self.assertEqual(calls, [])

    def test_unchanged_network_update_and_rollback_to_initial_identity_succeed(self):
        created, _ = self.run_lookup({
            "RequestType": "Create", "ResourceType": "Custom::InstallerNetwork",
            "ResourceProperties": dict(self.NETWORK),
        })
        initial_id = created[0][4]
        for old in (dict(self.NETWORK), {**self.NETWORK, "VpcId": "vpc-87654321"}):
            with self.subTest(previous=old["VpcId"]):
                response, calls = self.run_lookup({
                    "RequestType": "Update", "ResourceType": "Custom::InstallerNetwork",
                    "PhysicalResourceId": initial_id, "ResourceProperties": dict(self.NETWORK),
                    "OldResourceProperties": old,
                })
                self.assertEqual(response[0][2], "SUCCESS")
                self.assertEqual(response[0][4], initial_id)
                self.assertEqual([name for name, _ in calls], ["subnets", "vpcs"])

    def test_unknown_initial_network_identity_fails_closed(self):
        response, calls = self.run_lookup({
            "RequestType": "Update", "ResourceType": "Custom::InstallerNetwork",
            "PhysicalResourceId": "unknown-previous-network", "ResourceProperties": dict(self.NETWORK),
            "OldResourceProperties": dict(self.NETWORK),
        })
        self.assertEqual(response[0][2], "FAILED")
        self.assertEqual(calls, [])

    def test_ami_is_resolved_once_then_pinned_on_update(self):
        response, calls = self.run_lookup({
            "RequestType": "Create", "ResourceType": "Custom::InstallerImage", "ResourceProperties": {},
        })
        self.assertEqual(response[0][3], {"ImageId": "ami-12345678"})
        self.assertEqual(calls[0][0], "ami")
        response, calls = self.run_lookup({
            "RequestType": "Update", "ResourceType": "Custom::InstallerImage",
            "PhysicalResourceId": "ami-87654321", "ResourceProperties": {"InitialImageId": "ami-12345678"},
        })
        self.assertEqual(response[0][3], {"ImageId": "ami-87654321"})
        self.assertEqual(calls, [])


class FreshAccountStartupTests(unittest.TestCase):
    def test_real_web_modules_start_without_ai_exports_eks_or_aws_calls(self):
        if not (quick.ROOT / "ai-agent/console/web/dist/index.html").is_file():
            self.fail("Build the unified frontend before running standalone startup validation")
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            state, offline = base / "state", base / "offline"
            state.mkdir()
            offline.mkdir()
            config = {
                "user_pool_id": "ap-northeast-2_fixture", "client_id": "fixture",
                "domain": "fixture.auth.ap-northeast-2.amazoncognito.com",
                "public_host": "fixture.cloudfront.net", "lab_enabled": False,
            }
            (state / "host.json").write_text(json.dumps(config))
            (offline / "sitecustomize.py").write_text(
                "import boto3,json\n"
                f"CFG={config!r}\n"
                "class Stub:\n"
                " def get_parameter(self, **kwargs): return {'Parameter':{'Value':json.dumps(CFG)}}\n"
                " def get_paginator(self,name):\n"
                "  assert name=='list_exports'\n"
                "  return self\n"
                " def paginate(self): return iter([{'Exports':[]}])\n"
                "def client(self,name,*args,**kwargs):\n"
                " if name not in ('ssm','cloudformation'): raise AssertionError('AWS disabled: '+name)\n"
                " return Stub()\n"
                "def denied(*args,**kwargs): raise AssertionError('AWS resource calls disabled')\n"
                "boto3.Session.client=client\nboto3.Session.resource=denied\n"
            )
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("AWS_", "CONSOLE_", "WEB_CONFIG_", "AIOPS_", "DBOPS_", "PYTHONPATH"))}
            env.update(AWS_REGION="ap-northeast-2", AWS_EC2_METADATA_DISABLED="true",
                       PYTHONPATH=str(offline), WEB_CONFIG_PARAM="/fixture/console-web/config")
            with socket.socket() as socket_:
                socket_.bind(("127.0.0.1", 0))
                port = socket_.getsockname()[1]
            log_path = base / "web.log"
            with log_path.open("w") as log:
                console_argv = [sys.executable, "-u", str(quick.ROOT / "unified-console/run.py"),
                                "--web", "--port", str(port), "--state-dir", str(state / "modules")]
                process = _popen(
                    console_argv,
                    cwd=quick.ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                until = time.monotonic() + 30
                while time.monotonic() < until and process.poll() is None:
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=.5)
                    try:
                        connection.request("GET", "/auth/signed-out", headers={"Host": config["public_host"]})
                        response = connection.getresponse()
                        response.read()
                        if response.status == 200:
                            break
                    except OSError:
                        time.sleep(.1)
                    finally:
                        connection.close()
                else:
                    self.fail("Fresh web startup failed: " + log_path.read_text()[-3000:])
                self.assertIn("AI backend unavailable", log_path.read_text())
                # Nginx's dedicated health path is a separate local proxy. Stub
                # only that transport endpoint; all module APIs below are real.
                class Health(BaseHTTPRequestHandler):
                    def do_GET(self):
                        self.send_response(200)
                        self.end_headers()
                    def log_message(self, *_):
                        pass
                health = ThreadingHTTPServer(("127.0.0.1", 0), Health)
                worker = threading.Thread(target=health.serve_forever, daemon=True)
                worker.start()
                try:
                    source = quick.readiness_script().replace(
                        "Path('/var/lib/dbops-unified')", f"Path({str(state)!r})"
                    ).replace("127.0.0.1:8800", f"127.0.0.1:{health.server_port}"
                    ).replace("127.0.0.1:8790", f"127.0.0.1:{port}")
                    _load_source_module("host_readiness_rendered", source, "host-readiness")
                    self.assertIsNone(process.poll())
                finally:
                    health.shutdown()
                    health.server_close()
                    worker.join(2)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=3)
            self.assertEqual(process.returncode, 0)


if __name__ == "__main__":
    unittest.main()
