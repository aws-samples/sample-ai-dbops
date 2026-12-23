"""Offline release integrity and both CloudFormation network branches."""
import graphlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("build_release", ROOT / "console/host/build-release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)

def _load_inline_module(name, source):
    """CloudFormation ZipFile 의 인라인 Lambda 코드를 임시 파일에 써서 모듈로 불러온다 (exec 대신 importlib)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / (name + ".py")
        path.write_text(source, encoding="utf-8")
        module_spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
    return module


def evaluate(node, params):
    if not isinstance(node, dict):
        return node
    key, value = next(iter(node.items()))
    if key == "Ref":
        return params[value]
    args = [evaluate(v, params) for v in value]
    if key == "Fn::Equals":
        return args[0] == args[1]
    if key == "Fn::Not":
        return not args[0]
    if key == "Fn::And":
        return all(args)
    if key == "Fn::Or":
        return any(args)
    raise AssertionError(f"Unexpected assertion: {key}")


def dependencies(node, conditions):
    result = set()
    if isinstance(node, list):
        for item in node:
            result.update(dependencies(item, conditions))
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "Ref":
                result.add(value)
            elif key == "Fn::GetAtt":
                result.add(value[0])
            elif key == "Fn::If":
                result.update(dependencies(value[1] if conditions[value[0]] else value[2], conditions))
            elif key == "Fn::Sub":
                text, variables = (value, {}) if isinstance(value, str) else value
                result.update(name.split(".")[0] for name in re.findall(r"\$\{([^!][^}]*)\}", text)
                              if name not in variables)
                result.update(dependencies(variables, conditions))
            else:
                result.update(dependencies(value, conditions))
    return result


class QuickCreateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = release.load_cfn_yaml((ROOT / "console/host/quick-create.yaml").read_text())

    def test_both_network_modes_have_no_missing_resources_or_cycles(self):
        all_resources = self.template["Resources"]
        for new, domain in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(new_network=new, custom_domain=domain):
                conditions = {"CreateNetwork": new, "CustomDomain": domain}
                resources = {k: v for k, v in all_resources.items()
                             if v.get("Condition") is None or conditions[v["Condition"]]}
                graph = {}
                for name, resource in resources.items():
                    refs = dependencies(resource, conditions)
                    explicit = resource.get("DependsOn", [])
                    refs.update([explicit] if isinstance(explicit, str) else explicit)
                    resource_refs = refs & all_resources.keys()
                    self.assertFalse(resource_refs - resources.keys(), f"{name}: inactive dependency")
                    graph[name] = resource_refs
                self.assertEqual(set(graphlib.TopologicalSorter(graph).static_order()), set(resources))
                self.assertNotIn("Distribution", graph["ConsoleHost"])
                self.assertNotIn("ConsoleConfig", graph["ConsoleHost"])

    def test_existing_network_rejects_empty_and_duplicate_inputs(self):
        rule = self.template["Rules"]["ExistingNetworkInputs"]
        valid = {"NetworkMode": "Existing", "ExistingVpcId": "vpc-" + "1" * 17,
                 "ExistingPrivateSubnet1": "subnet-" + "2" * 17,
                 "ExistingPrivateSubnet2": "subnet-" + "3" * 17}

        def accepted(params):
            return not evaluate(rule["RuleCondition"], params) or all(
                evaluate(a["Assert"], params) for a in rule["Assertions"])

        self.assertTrue(accepted(valid))
        for field in ("ExistingVpcId", "ExistingPrivateSubnet1", "ExistingPrivateSubnet2"):
            self.assertFalse(accepted({**valid, field: ""}))
        self.assertFalse(accepted({**valid, "ExistingPrivateSubnet2": valid["ExistingPrivateSubnet1"]}))
        self.assertTrue(accepted({k: "New" if k == "NetworkMode" else "" for k in valid}))

    def test_installer_readiness_and_shared_network_lifecycle(self):
        resources = self.template["Resources"]
        self.assertEqual(resources["ReadyCondition"]["DependsOn"], "ConsoleConfig")
        self.assertFalse(any(r["Type"].startswith("AWS::Cognito::") for r in resources.values()))
        for resource in resources.values():
            if resource.get("Condition") == "CreateNetwork":
                self.assertEqual(resource["DeletionPolicy"], "RetainExceptOnCreate")
                self.assertEqual(resource["UpdateReplacePolicy"], "Retain")
        for domain in (False, True):
            self.assertNotIn("OriginSecret", dependencies(self.template["Outputs"],
                                                          {"CreateNetwork": True, "CustomDomain": domain}))

    def test_viewer_tls_follows_the_optional_custom_domain(self):
        template = self.template
        config = template["Resources"]["Distribution"]["Properties"]["DistributionConfig"]
        self.assertEqual(config["ViewerCertificate"], {
            "CloudFrontDefaultCertificate": {"Fn::If": ["CustomDomain", {"Ref": "AWS::NoValue"}, True]},
            "AcmCertificateArn": {"Fn::If": ["CustomDomain", {"Ref": "CertificateArn"}, {"Ref": "AWS::NoValue"}]},
            "SslSupportMethod": {"Fn::If": ["CustomDomain", "sni-only", {"Ref": "AWS::NoValue"}]},
            "MinimumProtocolVersion": "TLSv1.2_2021"})
        self.assertEqual(config["Aliases"], {"Fn::If": ["CustomDomain", [{"Ref": "DomainName"}], {"Ref": "AWS::NoValue"}]})
        public = {"Fn::If": ["CustomDomain", {"Ref": "DomainName"}, {"Fn::GetAtt": ["Distribution", "DomainName"]}]}
        text, variables = template["Resources"]["ConsoleConfig"]["Properties"]["Value"]["Fn::Sub"]
        self.assertIn('"public_origin":"https://${PublicHost}"', text)
        self.assertEqual(variables["PublicHost"], public)
        self.assertEqual(template["Outputs"]["ConsoleUrl"]["Value"], {"Fn::Sub": ["https://${PublicHost}/", {"PublicHost": public}]})
        rule = template["Rules"]["CustomDomainInputs"]
        for (domain, certificate), accepted in {("", ""): True, ("a.example.com", "arn"): True,
                                                ("a.example.com", ""): False, ("", "arn"): False}.items():
            values = {"DomainName": domain, "CertificateArn": certificate}
            self.assertEqual(all(evaluate(a["Assert"], values) for a in rule["Assertions"]), accepted)
        groups = template["Metadata"]["AWS::CloudFormation::Interface"]["ParameterGroups"]
        self.assertEqual({name for group in groups for name in group["Parameters"]}, set(template["Parameters"]))
        hosting = release.load_cfn_yaml((ROOT / "console/host/release-hosting.yaml").read_text())
        self.assertEqual(hosting["Resources"]["Distribution"]["Properties"]["DistributionConfig"]["ViewerCertificate"],
                         config["ViewerCertificate"])
        # Release scripts keep reading the CloudFront download address.
        self.assertEqual(hosting["Outputs"]["DownloadOrigin"]["Value"], {"Fn::Sub": "https://${Distribution.DomainName}"})
        self.assertEqual(hosting["Rules"]["CustomDomainInputs"]["Assertions"][0]["Assert"], rule["Assertions"][0]["Assert"])
        self.assertEqual(hosting["Conditions"]["CustomDomain"], template["Conditions"]["CustomDomain"])

    def test_additional_viewer_ips_default_closed_and_reject_ranges(self):
        parameter = self.template["Parameters"]["AdditionalClientIPv4s"]
        self.assertEqual(parameter["Default"], "")
        pattern = parameter["AllowedPattern"]
        for value in ("", "203.0.113.7", "198.51.100.8,198.51.100.9"):
            self.assertIsNotNone(re.fullmatch(pattern, value))
        for value in ("*", "0.0.0.0/0", "203.0.113.7/32", "203.0.113.700",
                      "198.51.100.8,", "198.51.100.8, 198.51.100.9", "::1", "';return true;//"):
            self.assertIsNone(re.fullmatch(pattern, value))

    def test_image_is_resolved_once_and_retained_on_update(self):
        resources = self.template["Resources"]
        self.assertEqual(resources["ConsoleHost"]["Properties"]["ImageId"],
                         {"Fn::GetAtt": ["PinnedHostImage", "ImageId"]})
        response, sdk = Mock(SUCCESS="SUCCESS", FAILED="FAILED"), Mock()
        sdk.client.return_value.get_parameter.return_value = {"Parameter": {"Value": "ami-" + "1" * 17}}
        with patch.dict("sys.modules", {"boto3": sdk, "cfnresponse": response}):
            namespace = vars(_load_inline_module("network_lookup", resources["NetworkLookup"]["Properties"]["Code"]["ZipFile"]))
        event = {"RequestType": "Create", "ResourceType": "Custom::InstallerImage",
                 "ResourceProperties": {"InitialImageId": ""}}
        namespace["handler"](event, None)
        self.assertEqual(response.send.call_args.args[3], {"ImageId": "ami-" + "1" * 17})
        sdk.client.return_value.get_parameter.reset_mock()
        namespace["handler"]({**event, "RequestType": "Update", "PhysicalResourceId": "ami-" + "2" * 17}, None)
        self.assertEqual(response.send.call_args.args[3], {"ImageId": "ami-" + "2" * 17})
        sdk.client.return_value.get_parameter.assert_not_called()
        namespace["handler"]({**event, "ResourceProperties": {"InitialImageId": "ami-" + "3" * 17}}, None)
        self.assertEqual(response.send.call_args.args[3], {"ImageId": "ami-" + "3" * 17})
        sdk.client.return_value.get_parameter.assert_not_called()

    def test_mysql_client_is_installed_from_pinned_release_files(self):
        user_data = self.template["Resources"]["ConsoleHost"]["Properties"]["UserData"]["Fn::Base64"]["Fn::Sub"]
        self.assertNotIn("mariadb105", user_data)
        self.assertIn("--require-hashes --no-deps -r /opt/dbmon/scripts/requirements-mysql.txt", user_data)
        self.assertIn("/opt/dbmon/scripts/dbops-mysql.py", user_data)
        self.assertIn("/usr/local/bin/dbops-mysql", user_data)
        self.assertTrue(release.eligible("scripts/dbops-mysql.py"))
        self.assertTrue(release.eligible("scripts/requirements-mysql.txt"))

    def test_release_excludes_local_state_credentials_and_unneeded_content(self):
        for name in ["config.yaml", ".aws/credentials", "console/.env", "console/.console/draft.json",
                     "console/state.json", "console/token.key", "console/web/node_modules/x.js",
                     "console/web/dist/index.html", "docs/private.md", "console/README.md",
                     "infrastructure/eks-cluster-resolved.yaml", "../deploy.sh", "/deploy.sh"]:
            with self.subTest(name=name):
                self.assertFalse(release.eligible(name))
        for name in ["deploy.sh", "config.example.yaml", "console/server.py",
                     "console/web/package-lock.json", "THIRD-PARTY-LICENSES.md",
                     "scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py",
                     "scripts/dbops-mysql.py", "scripts/requirements-mysql.txt"]:
            self.assertTrue(release.eligible(name))

    def test_archive_and_rendered_template_are_consistent_and_reproducible(self):
        first, names = release.package(ROOT)
        second, _ = release.package(ROOT)
        self.assertIn("scripts/cloudwatch-scope.py", names)
        self.assertIn("scripts/lib/dbops_cloudwatch_scope.py", names)
        self.assertIn("scripts/dbops-mysql.py", names)
        self.assertIn("scripts/requirements-mysql.txt", names)
        self.assertEqual(first, second)
        with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as archive:
            self.assertEqual(archive.getnames(), names)
            self.assertTrue(all(m.isfile() and m.uid == 0 and m.mtime == 0 for m in archive.getmembers()))
        with tempfile.TemporaryDirectory() as tmp:
            directory = release.build(ROOT, Path(tmp), "example-unpublished-code-release", "ap-northeast-2", "us-west-2")
            manifest = json.loads((directory / "manifest.json").read_text())
            template = json.loads((directory / "quick-create.json").read_text())
            self.assertFalse(manifest["published"])
            self.assertEqual(manifest["archive_sha256"], hashlib.sha256(first).hexdigest())
            self.assertEqual(template["Parameters"]["ArtifactSha256"]["Default"], manifest["archive_sha256"])
            fragment = urlparse(manifest["launch_url"]).fragment
            params = parse_qs(fragment.split("?", 1)[1])
            self.assertEqual(fragment.split("?", 1)[0], "/stacks/create/review")
            self.assertEqual(params["stackName"], ["dbmon-console"])
            self.assertTrue(params["templateURL"][0].endswith("/quick-create.json"))
            self.assertIn(".s3.us-west-2.amazonaws.com/", params["templateURL"][0])
            self.assertEqual(urlparse(manifest["launch_url"]).hostname, "ap-northeast-2.console.aws.amazon.com")
            self.assertEqual(manifest["template_sha256"],
                             hashlib.sha256((directory / "quick-create.json").read_bytes()).hexdigest())
            self.assertLess((directory / "quick-create.json").stat().st_size, 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
