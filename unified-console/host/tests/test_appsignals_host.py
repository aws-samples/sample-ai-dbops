"""Application Signals host contracts: packaging, templates, deploy option; no AWS."""
import functools
import contextlib
import copy
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _popen(argv, **kwargs):
    """Start argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package = load("appsignals_host_package", "package.py")
render = load("appsignals_host_render", "render-template.py")
quick = load("appsignals_host_quick_create", "render-quick-create.py")
deploy = load("appsignals_host_deploy", "deploy.py")

APPSIGNALS_FILES = {
    "ai-agent/console/appsignals_api.py",
    "ai-agent/console/appsignals_routes.py",
    "ai-agent/workflow/app_services.json",
    "ai-agent/harness-project/prompts/application/ask.md",
}
WORKSTATION_ONLY = ("ai-agent/appsignals-mcp/",)
# Service investigation tool: the console's AI stack deployment builds and deploys it when the
# wizard option is on, so the files that path needs ship. Written out on purpose.
SERVICE_TOOL_FILES = {"ai-agent/appsignals-mcp/" + name for name in (
    "deploy-console.sh", "template.yaml", "build.py", "requirements.txt", "main.py", "tool_policy.py",
    "trace_finder.py", "operation_filter.py", "smoke.py", "console_calls.py")}
# Everything else in that folder stays on the workstation: deploy.sh creates change sets with the
# caller's own credentials (on a host: the host role, not the stack operation role).
WORKSTATION_FIXTURES = [
    "ai-agent/appsignals-mcp/deploy.sh", "ai-agent/appsignals-mcp/calls-sample.json",
    "ai-agent/appsignals-mcp/README.md", "ai-agent/appsignals-mcp/tests/test_template.py",
    "ai-agent/appsignals-mcp/tests/fixtures/list_services.json", "ai-agent/appsignals-mcp/cleanup.sh",
    "ai-agent/appsignals-mcp/deploy-local.sh", "ai-agent/appsignals-mcp/notes.py",
    "ai-agent/appsignals-mcp/extra/main.py",
]
READ_STATEMENTS = {
    "ReadApplicationSignals": [
        "application-signals:ListServices", "application-signals:ListServiceOperations",
        "application-signals:ListServiceDependencies", "application-signals:ListServiceDependents",
        "application-signals:ListServiceLevelObjectives",
        "application-signals:BatchGetServiceLevelObjectiveBudgetReport",
    ],
    "ReadTraces": ["xray:GetTraceSummaries", "xray:BatchGetTraces"],
}
DENY_SIDS = ["DenyTaskTokenUse", "DenyExecutionTampering", "DenyDirectExecutor",
             "DenyAgentFunctionChanges", "DenyRecordWrites", "DenyAgentSecrets"]
ADMINISTRATOR_ACCESS = {"Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/AdministratorAccess"}
# The unified host role is not edited by this feature. The commit below is the last one that
# changed either unified template before the feature; the hashes are SHA-256 of the role
# resource serialised in file order with separators (",", ":").
ROLE_COMMIT = "c7ce36d"
ROLE_SHA256 = {
    "console-host.json": "5f8f898885979999934e6cecffb5b2753e1a85352d49db6bbaef32dbdb151eb4",
    "quick-create.json": "779188cd48ba94f606667b46396a9d01dedc532ba1beac701705464aa5c8e32f",
}
# Documentation placeholders only; no real account or network is named here.
ACCOUNT = "111122223333"
# The guard rules run when cfn-guard is named by CFN_GUARD (spec K11) or is on PATH.
def _cfn_guard_binary():
    """The cfn-guard binary named by CFN_GUARD, else the one on PATH, else "" (the guard test is then skipped)."""
    return os.environ.get("CFN_GUARD") or shutil.which("cfn-guard") or ""


CFN_GUARD = _cfn_guard_binary()
ADMIN_ARN = "arn:aws:sts::" + ACCOUNT + ":assumed-role/Admin/fixture"


def statements(template):
    return template["Resources"]["ConsoleRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]


def role_text(template):
    """The ConsoleRole resource as text, key order as in the file."""
    return json.dumps(template["Resources"]["ConsoleRole"], ensure_ascii=False, separators=(",", ":"))


def actions_of(statement):
    listed = statement.get("Action", [])
    return listed if isinstance(listed, list) else [listed]


def web_config(template, **values):
    """Substitute the web configuration the way CloudFormation would; return the parsed JSON."""
    text = template["Resources"]["WebConfigParam"]["Properties"]["Value"]["Fn::Sub"][0]
    raw = {"CentralOptionsJson": "[]", "MetricsSourceJson": "{}", **values}
    return json.loads(re.sub(r"\$\{([^}]+)\}", lambda m: raw.get(m.group(1), "fixture"), text))


class PackagingRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        for name in package.REQUIRED:
            self.write(name, b"{}\n")
        self.write(package.DIST + "/index.html", b'<script type="module" src="/assets/app.js"></script>')
        self.write(package.DIST + "/assets/app.js", b"console.log('fixture');\n")

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def names(self):
        _, manifest = package.package(self.root)
        return {item["path"] for item in manifest["files"]}

    def test_appsignals_runtime_files_are_required_and_ship(self):
        self.assertTrue(APPSIGNALS_FILES.issubset(package.REQUIRED))
        for name in sorted(APPSIGNALS_FILES):
            with self.subTest(name=name):
                self.assertTrue(package.eligible(name))
        self.assertTrue(APPSIGNALS_FILES.issubset(self.names()))
        for name in sorted(APPSIGNALS_FILES):
            with self.subTest(missing=name):
                path = self.root / name
                saved = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(ValueError, "Required runtime files are missing: " + re.escape(name)):
                    package.package(self.root)
                path.write_bytes(saved)

    def test_service_tool_files_are_required_and_ship(self):
        self.assertEqual(package.SERVICE_TOOL_FILES, SERVICE_TOOL_FILES)
        self.assertTrue(SERVICE_TOOL_FILES.issubset(package.REQUIRED))
        for name in sorted(SERVICE_TOOL_FILES):
            with self.subTest(name=name):
                self.assertTrue(package.eligible(name))
        self.assertTrue(SERVICE_TOOL_FILES.issubset(self.names()))
        for name in sorted(SERVICE_TOOL_FILES):
            with self.subTest(missing=name):
                path = self.root / name
                saved = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(ValueError, "Required runtime files are missing: " + re.escape(name)):
                    package.package(self.root)
                path.write_bytes(saved)

    def test_workstation_deploy_tooling_is_never_packaged(self):
        for name in WORKSTATION_FIXTURES:
            self.write(name, b"workstation fixture\n")
            with self.subTest(name=name):
                self.assertFalse(package.eligible(name))
        # The exclusion is limited to that prefix: files next to it and the
        # console's own runtime modules still ship.
        neighbours = ["installer/app-signals/enable-app-signals.sh", "ai-agent/appsignals-mcp.yaml"]
        for name in neighbours:
            self.write(name, b"neighbour fixture\n")
        names = self.names()
        # Of that folder only the listed files ship: a file added there later stays out by default.
        self.assertEqual({name for name in names if name.startswith(WORKSTATION_ONLY)}, SERVICE_TOOL_FILES)
        self.assertTrue(set(neighbours).issubset(names))
        self.assertTrue(APPSIGNALS_FILES.issubset(names))


class ActualReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive, cls.manifest = package.package(package.ROOT)
        cls.names = {item["path"] for item in cls.manifest["files"]}

    def test_real_release_ships_the_screen_and_not_the_workstation_tooling(self):
        self.assertTrue(APPSIGNALS_FILES.issubset(self.names))
        self.assertEqual({name for name in self.names if name.startswith(WORKSTATION_ONLY)}, SERVICE_TOOL_FILES)
        with tarfile.open(fileobj=io.BytesIO(self.archive), mode="r:gz") as archive:
            members = archive.getnames()
            self.assertEqual({name for name in members if name.startswith(WORKSTATION_ONLY)}, SERVICE_TOOL_FILES)
            # The console job runs deploy-console.sh; the workstation script (change sets with the
            # caller's own credentials) is not there to be run by mistake.
            self.assertEqual(archive.getmember("ai-agent/appsignals-mcp/deploy-console.sh").mode, 0o755)
            self.assertNotIn("ai-agent/appsignals-mcp/deploy.sh", members)
            console_script = archive.extractfile("ai-agent/appsignals-mcp/deploy-console.sh").read().decode("utf-8")
            self.assertNotIn("create-change-set", console_script)
            self.assertNotIn("delete-stack", console_script)
            self.assertTrue(APPSIGNALS_FILES.issubset(members))
            services = json.load(archive.extractfile("ai-agent/workflow/app_services.json"))
        # The sample APIs and their failure scenarios are not part of the release:
        # no scenario module, no sample service code, and no preconfigured service.
        self.assertEqual([name for name in members if name.startswith((
            "ai-agent/console/applab/", "app-signals/services/", "app-signals/existing-infra/", "app-signals/k8s/"))], [])
        self.assertEqual(services, {"version": 1, "namespace": "", "target_prefix": "svc-", "services": []})
        listed = subprocess.check_output(
            ["git", "-C", str(package.ROOT), "ls-files", "-c", "-o", "--exclude-standard", "-z"]).decode().split("\0")
        for name in listed:
            if name.startswith(WORKSTATION_ONLY):
                with self.subTest(name=name):
                    self.assertEqual(package.eligible(name), name in SERVICE_TOOL_FILES)
        self.assertIn("ai-agent/appsignals-mcp/deploy.sh", listed)

    def test_extracted_release_serves_appsignals_without_cluster_or_ai_stacks(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            root = base / "app"
            root.mkdir()
            with tarfile.open(fileobj=io.BytesIO(self.archive), mode="r:gz") as archive:
                for member in archive.getmembers():
                    self.assertTrue(member.isfile())
                    target = root / member.name
                    self.assertTrue(target.resolve().is_relative_to(root))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.extractfile(member).read())
                    target.chmod(member.mode)
            # Any boto3 service call fails before it can reach AWS: the AI
            # backend cannot discover its stacks, exactly as in an account
            # that has none.
            stub = base / "offline"
            stub.mkdir()
            (stub / "sitecustomize.py").write_text(
                "import boto3\n"
                "def denied(*args, **kwargs): raise AssertionError('AWS calls are disabled in the package test')\n"
                "boto3.Session.client = denied\nboto3.Session.resource = denied\n")
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("AWS_", "CONSOLE_", "WEB_CONFIG_", "AIOPS_", "DBOPS_", "PYTHONPATH"))}
            env.update(AWS_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true", PYTHONPATH=str(stub),
                       PYTHONUNBUFFERED="1")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            console_argv = [sys.executable, str(root / "unified-console/run.py"), "--port", str(port),
                            "--state-dir", str(base / "state")]
            process = _popen(
                console_argv, cwd=root, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            lines, seen = queue.Queue(), []

            def drain():
                for line in process.stdout:
                    lines.put(line)

            worker = threading.Thread(target=drain, daemon=True)
            worker.start()
            token = None

            def request(path):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                try:
                    conn.request("GET", path, headers={"X-Console-Token": token})
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            try:
                until = time.monotonic() + 30
                while token is None and time.monotonic() < until and process.poll() is None:
                    try:
                        line = lines.get(timeout=.2)
                    except queue.Empty:
                        continue
                    seen.append(line)
                    match = re.search(r"#token=([A-Za-z0-9_-]+)", line)
                    if match:
                        token = match.group(1)
                self.assertIsNotNone(token, "Extracted unified console failed to start: " + "".join(seen)[-800:])
                status, overview = request("/api/appsignals/overview")
                self.assertEqual(status, 200, overview)
                self.assertEqual(overview["state"], "no_cluster")
                self.assertEqual(overview["services"], [])
                self.assertIs(overview["investigate_ready"], False)
                status, fleet = request("/api/fleet")
                self.assertEqual(status, 503, fleet)
                self.assertEqual(fleet["code"], "agent_unavailable")
                status, config = request("/api/config")
                self.assertEqual(status, 200, config)
                self.assertEqual(config["appsignals"], {"configured": False})
                self.assertNotIn("app_scenarios_enabled", config)
                self.assertIs(config["modules"]["agent"]["ready"], False)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=3)
                worker.join(2)
                process.stdout.close()
            self.assertEqual(process.returncode, 0)


class TemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_text = (HERE / "console-host.json").read_text()
        cls.quick_text = (HERE / "quick-create.json").read_text()
        cls.host = json.loads(cls.host_text)
        cls.quick = json.loads(cls.quick_text)
        cls.source_text = (ROOT / "ai-agent/web/console-web.yaml").read_text()

    def test_rendered_templates_equal_the_committed_ones(self):
        before = (HERE / "console-host.json").read_bytes(), (HERE / "quick-create.json").read_bytes()
        self.assertEqual(render.rendered(render.build()), self.host_text)
        # quick.build() starts from the committed console-host.json, which the
        # line above proved to be the current render of the source template.
        self.assertEqual(json.dumps(quick.build(), ensure_ascii=False, separators=(",", ":")) + "\n",
                         self.quick_text)
        self.assertEqual(((HERE / "console-host.json").read_bytes(), (HERE / "quick-create.json").read_bytes()),
                         before)
        # deploy.py uploads console-host.json to S3 (TemplateURL): over the 51,200-byte TemplateBody limit,
        # within CloudFormation's 1 MB limit for a template in S3.
        self.assertGreater(len(before[0]), 51_200)
        self.assertLessEqual(len(before[0]), deploy.TEMPLATE_URL_LIMIT)

    def test_scenario_switch_is_gone_from_every_template(self):
        for text in (self.host_text, self.quick_text, self.source_text):
            self.assertNotIn("EnableAppScenarios", text)
            self.assertNotIn("app_scenarios_enabled", text)
        for name, template in (("console-host.json", self.host), ("quick-create.json", self.quick)):
            with self.subTest(template=name):
                config = web_config(template)
                self.assertNotIn("lab_enabled", config)
                self.assertNotIn("lab_group", config)
                self.assertEqual((config["eks_cluster_name"], config["account_id"]), ("fixture", "fixture"))
                self.assertEqual(template["Resources"]["MetricsAccessEntry"]["Properties"]["KubernetesGroups"],
                                 ["dbops-unified-metrics"])
                for gone in ("EnableLab", "LabGroup"):
                    self.assertNotIn(gone, template["Parameters"])
                for gone in ("LabAccessEntry", "LabUserGroup"):
                    self.assertNotIn(gone, template["Resources"])
                self.assertNotIn("LabOn", template["Conditions"])
                self.assertNotIn("dbops-lab", json.dumps(template))

    def test_quick_create_rules_and_the_optional_access_entry(self):
        rules = self.quick["Rules"]
        self.assertNotIn("AppScenariosRequireExistingCluster", rules)
        self.assertNotIn("LabRequiresExistingCluster", rules)
        self.assertEqual(self.quick["Resources"]["MetricsAccessEntry"]["Condition"], "MetricsSelected")
        # The host template's only rule pairs the optional custom domain inputs; quick-create keeps it.
        self.assertEqual(set(self.host["Rules"]), {"CustomDomainInputs"})
        self.assertEqual(rules["CustomDomainInputs"], self.host["Rules"]["CustomDomainInputs"])

    def test_host_role_is_left_exactly_as_it_was(self):
        for name, template in (("console-host.json", self.host), ("quick-create.json", self.quick)):
            with self.subTest(template=name):
                self.assertEqual(hashlib.sha256(role_text(template).encode()).hexdigest(), ROLE_SHA256[name])
                shown = subprocess.run(
                    ["git", "-C", str(ROOT), "show", ROLE_COMMIT + ":unified-console/host/" + name],
                    capture_output=True)
                if shown.returncode:
                    # A checkout without that commit (shallow clone, source archive):
                    # the pinned hash above is the comparison.
                    continue
                self.assertEqual(role_text(template), role_text(json.loads(shown.stdout)))

    def test_administrator_access_grants_the_reads_and_the_denies_remain(self):
        source = render.yaml.load(self.source_text, Loader=render.Loader)["Resources"]["ConsoleRole"]["Properties"]
        source_sids = [statement["Sid"] for statement in source["Policies"][0]["PolicyDocument"]["Statement"]]
        # The scoped AI-only role has no administrator policy, so it needs the two statements.
        self.assertEqual(tuple(sid for sid in source_sids if sid in READ_STATEMENTS), render.APPSIGNALS_READ_SIDS)
        self.assertEqual(set(render.APPSIGNALS_READ_SIDS), set(READ_STATEMENTS))
        self.assertNotIn("AdministratorAccess", json.dumps(source["ManagedPolicyArns"]))
        for name, template in (("console-host.json", self.host), ("quick-create.json", self.quick)):
            with self.subTest(template=name):
                role = template["Resources"]["ConsoleRole"]["Properties"]
                self.assertEqual(role["ManagedPolicyArns"].count(ADMINISTRATOR_ACCESS), 1)
                self.assertEqual(len(role["Policies"]), 1)
                listed = statements(template)
                sids = [statement["Sid"] for statement in listed]
                self.assertEqual(len(sids), len(set(sids)))
                for sid in READ_STATEMENTS:
                    self.assertNotIn(sid, sids)
                named = [action for statement in listed for action in actions_of(statement)
                         if action.lower().startswith(("application-signals:", "xray:"))]
                self.assertEqual(named, [])
                self.assertEqual([statement["Sid"] for statement in listed if "NotAction" in statement], [])
                # Nothing else of the source role is dropped by the render.
                dropped = set(source_sids) - set(sids)
                self.assertEqual(dropped, {"AskHarness", *READ_STATEMENTS, *render.RECORD_KEY_SIDS})
                for sid in DENY_SIDS:
                    self.assertEqual(listed[sids.index(sid)]["Effect"], "Deny")
                    self.assertFalse([action for action in actions_of(listed[sids.index(sid)])
                                      if action.lower().startswith(("application-signals:", "xray:", "cloudwatch:"))])
                # The access entry still names this role and nothing else changed on it.
                self.assertEqual(template["Resources"]["MetricsAccessEntry"]["Properties"]["PrincipalArn"],
                                 {"Fn::GetAtt": ["ConsoleRole", "Arn"]})

    def test_guards_pin_the_untouched_role(self):
        for name in ("console-host.guard", "quick-create.guard"):
            with self.subTest(guard=name):
                text = (HERE / name).read_text()
                self.assertNotIn("rule appsignals_reads_only", text)
                rule = text.split("rule appsignals_role_unchanged {", 1)[1]
                self.assertIn("Statement[ Sid in ['ReadApplicationSignals', 'ReadTraces'] ] empty", rule)
                self.assertIn("Statement[*].Action[*] != /(?i)^(application-signals|xray):/", rule)
                self.assertIn("Statement[*].NotAction !exists", rule)
                self.assertIn('some Resources.ConsoleRole.Properties.ManagedPolicyArns[*] == '
                              '{ "Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/AdministratorAccess" }', rule)
                for sid in ("DenyTaskTokenUse", "DenyDirectExecutor", "DenyRecordWrites", "DenyAgentSecrets"):
                    self.assertIn("Statement[ Sid == '" + sid + "' ].Effect == 'Deny'", text)

    @unittest.skipUnless(CFN_GUARD and os.access(CFN_GUARD, os.X_OK),
                         "set CFN_GUARD to the cfn-guard binary to run the guard rules")
    def test_guard_rules_accept_the_templates_and_reject_an_edited_role(self):
        def tampered(template, change):
            changed = copy.deepcopy(template)
            change(changed["Resources"]["ConsoleRole"]["Properties"])
            return changed

        def listed(role):
            return role["Policies"][0]["PolicyDocument"]["Statement"]

        def by_sid(role, sid):
            return next(statement for statement in listed(role) if statement["Sid"] == sid)

        def add(statement):
            return lambda role: listed(role).append(statement)

        reads = [{"Sid": sid, "Effect": "Allow", "Action": actions, "Resource": "*"}
                 for sid, actions in READ_STATEMENTS.items()]
        cases = {
            "committed": (lambda role: None, True),
            # The two scoped statements must not come back, not even as exact reads.
            "application signals statement added": (add(reads[0]), False),
            "traces statement added": (add(reads[1]), False),
            "both statements added": (lambda role: listed(role).extend(reads), False),
            # Neither service may be named under another Sid, whatever the verb or spelling.
            "read under another sid": (add({"Sid": "Other", "Effect": "Allow",
                                            "Action": ["xray:GetTraceSummaries"], "Resource": "*"}), False),
            "write under another sid": (add({"Sid": "Other", "Effect": "Allow",
                                             "Action": "xray:PutTraceSegments", "Resource": "*"}), False),
            "delete": (add({"Sid": "Other", "Effect": "Allow",
                            "Action": ["application-signals:DeleteServiceLevelObjective"], "Resource": "*"}), False),
            "wildcard": (add({"Sid": "Other", "Effect": "Allow", "Action": ["xray:*"], "Resource": "*"}), False),
            "upper-case service": (add({"Sid": "Other", "Effect": "Allow",
                                        "Action": "Application-Signals:ListServices", "Resource": "*"}), False),
            "lower-case action": (add({"Sid": "Other", "Effect": "Allow",
                                       "Action": ["xray:puttracesegments"], "Resource": "*"}), False),
            "appended to an existing statement": (lambda role: by_sid(role, "ReadCloudWatchMetrics").update(
                Action=["cloudwatch:GetMetricData", "xray:BatchGetTraces"]), False),
            "deny naming the service": (add({"Sid": "Other", "Effect": "Deny",
                                             "Action": ["xray:BatchGetTraces"], "Resource": "*"}), False),
            "not action": (add({"Sid": "Other", "Effect": "Allow", "NotAction": "s3:*", "Resource": "*"}), False),
            # The reads come from this managed policy; without it the screen has no permission.
            "administrator policy removed": (lambda role: role["ManagedPolicyArns"].remove(ADMINISTRATOR_ACCESS), False),
            "administrator policy replaced": (lambda role: role["ManagedPolicyArns"].__setitem__(
                role["ManagedPolicyArns"].index(ADMINISTRATOR_ACCESS),
                {"Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/ReadOnlyAccess"}), False),
            # The pinned denies are still enforced by their own rule.
            "deny weakened": (lambda role: by_sid(role, "DenyRecordWrites").update(Effect="Allow"), False),
        }
        with tempfile.TemporaryDirectory() as temporary:
            for name, template in (("console-host", self.host), ("quick-create", self.quick)):
                for label, (change, accepted) in cases.items():
                    with self.subTest(template=name, case=label):
                        data = Path(temporary) / (name + ".json")
                        data.write_text(json.dumps(tampered(template, change)))
                        guard_argv = [CFN_GUARD, "validate", "--data", str(data),
                                      "--rules", str(HERE / (name + ".guard"))]
                        result = _run(guard_argv, capture_output=True, text=True)
                        self.assertEqual(result.returncode == 0, accepted, result.stdout[-600:])

    def test_api_gateway_requires_the_api_key_that_only_cloudfront_sends(self):
        secret = {"Fn::Sub": "{{resolve:secretsmanager:${OriginSecret}:SecretString}}"}
        for name, template in (("console-host.json", self.host), ("quick-create.json", self.quick)):
            with self.subTest(template=name):
                resources = template["Resources"]
                for method in ("ProxyMethod", "RootMethod"):
                    props = resources[method]["Properties"]
                    self.assertEqual((props["AuthorizationType"], props["ApiKeyRequired"]), ("NONE", True))
                    self.assertEqual(props["Integration"]["ResponseTransferMode"], "STREAM")
                # The key value is the origin secret, resolved by CloudFormation; the template holds no key.
                self.assertEqual(resources["OriginApiKey"]["Properties"]["Value"], secret)
                self.assertIs(resources["OriginApiKey"]["Properties"]["Enabled"], True)
                headers = {header["HeaderName"]: header["HeaderValue"] for header in
                           resources["Distribution"]["Properties"]["DistributionConfig"]["Origins"][0]["OriginCustomHeaders"]}
                self.assertEqual(headers, {"X-DBOps-Origin": secret, "x-api-key": secret})
                self.assertEqual(resources["OriginUsagePlan"]["Properties"]["ApiStages"],
                                 [{"ApiId": {"Ref": "RestApi"}, "Stage": {"Ref": "ApiStage"}}])
                self.assertNotIn("Quota", resources["OriginUsagePlan"]["Properties"])
                self.assertEqual(resources["OriginUsagePlanKey"]["Properties"],
                                 {"KeyId": {"Ref": "OriginApiKey"}, "KeyType": "API_KEY",
                                  "UsagePlanId": {"Ref": "OriginUsagePlan"}})
                # An update that starts requiring the key changes CloudFront first, then the stage.
                self.assertIn("Distribution", resources["ApiStage"]["DependsOn"])
                self.assertNotIn("DependsOn", resources["Distribution"])
                # Changed methods get a new deployment (the stage serves a snapshot); the superseded one is the only
                # removal of the update and deploy.py accepts it (AWS::ApiGateway::Deployment).
                deployments = [logical for logical, resource in resources.items()
                               if resource["Type"] == "AWS::ApiGateway::Deployment"]
                self.assertEqual(len(deployments), 1)
                self.assertNotEqual(deployments[0], "ApiDeployment74b0a93d04e9")
                self.assertEqual(resources["ApiStage"]["Properties"]["DeploymentId"], {"Ref": deployments[0]})
                self.assertNotIn("TemplateBody", json.dumps(resources))

    def test_viewer_tls_follows_the_optional_custom_domain(self):
        source = render.yaml.load(self.source_text, Loader=render.Loader)
        public = {"Fn::If": ["CustomDomain", {"Ref": "DomainName"}, {"Fn::GetAtt": ["Distribution", "DomainName"]}]}
        for name, template in (("console-web.yaml", source), ("console-host.json", self.host),
                               ("quick-create.json", self.quick)):
            with self.subTest(template=name):
                config = template["Resources"]["Distribution"]["Properties"]["DistributionConfig"]
                self.assertEqual(config["ViewerCertificate"], {
                    "CloudFrontDefaultCertificate": {"Fn::If": ["CustomDomain", {"Ref": "AWS::NoValue"}, True]},
                    "AcmCertificateArn": {"Fn::If": ["CustomDomain", {"Ref": "CertificateArn"}, {"Ref": "AWS::NoValue"}]},
                    "SslSupportMethod": {"Fn::If": ["CustomDomain", "sni-only", {"Ref": "AWS::NoValue"}]},
                    "MinimumProtocolVersion": "TLSv1.2_2021"})
                self.assertEqual(config["Aliases"], {"Fn::If": ["CustomDomain", [{"Ref": "DomainName"}],
                                                                {"Ref": "AWS::NoValue"}]})
                self.assertEqual(template["Conditions"]["CustomDomain"], {"Fn::And": [
                    {"Fn::Not": [{"Fn::Equals": [{"Ref": "DomainName"}, ""]}]},
                    {"Fn::Not": [{"Fn::Equals": [{"Ref": "CertificateArn"}, ""]}]}]})
                for parameter in ("DomainName", "CertificateArn"):
                    self.assertEqual(template["Parameters"][parameter]["Default"], "")
                # Sign-in redirects, the host's public name and the console address all follow the domain.
                client = template["Resources"]["UserPoolClient"]["Properties"]
                for field, path in (("CallbackURLs", "/auth/callback"), ("LogoutURLs", "/auth/signed-out")):
                    self.assertEqual(client[field], [{"Fn::Sub": ["https://${PublicHost}" + path, {"PublicHost": public}]}])
                text, variables = template["Resources"]["WebConfigParam"]["Properties"]["Value"]["Fn::Sub"]
                self.assertIn('"public_host":"${PublicHost}"', text)
                self.assertEqual(variables["PublicHost"], public)
                self.assertEqual(template["Outputs"]["ConsoleUrl"]["Value"],
                                 {"Fn::Sub": ["https://${PublicHost}/", {"PublicHost": public}]})
                self.assertEqual(template["Outputs"]["DistributionDomainName"]["Value"],
                                 {"Fn::GetAtt": ["Distribution", "DomainName"]})
        domain = re.compile(self.host["Parameters"]["DomainName"]["AllowedPattern"])
        for value in ("", "console.example.com", "a-b.c.example.org"):
            self.assertIsNotNone(domain.fullmatch(value), value)
        for value in ("Console.example.com", "example", "-a.example.com", "a..example.com", "a.example.com.",
                      "a.example.com;", "*.example.com"):
            self.assertIsNone(domain.fullmatch(value), value)
        certificate = re.compile(self.host["Parameters"]["CertificateArn"]["AllowedPattern"])
        self.assertIsNotNone(certificate.fullmatch(
            "arn:aws:acm:us-east-1:" + ACCOUNT + ":certificate/0123abcd-0123-4567-89ab-0123456789ab"))
        self.assertIsNone(certificate.fullmatch(
            "arn:aws:acm:ap-northeast-2:" + ACCOUNT + ":certificate/0123abcd-0123-4567-89ab-0123456789ab"))

    def test_custom_domain_rule_requires_both_inputs_or_neither(self):
        def evaluate(node, values):
            if not isinstance(node, dict):
                return node
            key, value = next(iter(node.items()))
            if key == "Ref":
                return values[value]
            args = [evaluate(item, values) for item in value]
            return {"Fn::Equals": lambda: args[0] == args[1], "Fn::Not": lambda: not args[0],
                    "Fn::And": lambda: all(args), "Fn::Or": lambda: any(args)}[key]()

        rule = self.host["Rules"]["CustomDomainInputs"]
        self.assertNotIn("RuleCondition", rule)
        cases = {("", ""): True, ("console.example.com", "arn"): True,
                 ("console.example.com", ""): False, ("", "arn"): False}
        for (domain, certificate), accepted in cases.items():
            with self.subTest(domain=domain, certificate=certificate):
                values = {"DomainName": domain, "CertificateArn": certificate}
                self.assertEqual(all(evaluate(a["Assert"], values) for a in rule["Assertions"]), accepted)

    @unittest.skipUnless(CFN_GUARD and os.access(CFN_GUARD, os.X_OK),
                         "set CFN_GUARD to the cfn-guard binary to run the guard rules")
    def test_guard_rules_reject_an_api_open_to_requests_without_the_key(self):
        def origin(template):
            return template["Resources"]["Distribution"]["Properties"]["DistributionConfig"]["Origins"][0]

        cases = {
            "committed": (lambda template: None, True),
            "proxy key not required": (lambda t: t["Resources"]["ProxyMethod"]["Properties"].update(ApiKeyRequired=False), False),
            "root key not required": (lambda t: t["Resources"]["RootMethod"]["Properties"].pop("ApiKeyRequired"), False),
            "key header missing": (lambda t: origin(t)["OriginCustomHeaders"].pop(), False),
            "other header": (lambda t: origin(t)["OriginCustomHeaders"].append({"HeaderName": "X-Other", "HeaderValue": "x"}), False),
            "plan of another stage": (lambda t: t["Resources"]["OriginUsagePlan"]["Properties"]["ApiStages"][0].update(
                Stage="other"), False),
        }
        with tempfile.TemporaryDirectory() as temporary:
            for name, template in (("console-host", self.host), ("quick-create", self.quick)):
                for label, (change, accepted) in cases.items():
                    with self.subTest(template=name, case=label):
                        changed = copy.deepcopy(template)
                        change(changed)
                        data = Path(temporary) / (name + ".json")
                        data.write_text(json.dumps(changed))
                        result = _run([CFN_GUARD, "validate", "--data", str(data), "--rules", str(HERE / (name + ".guard"))],
                                      capture_output=True, text=True)
                        self.assertEqual(result.returncode == 0, accepted, result.stdout[-600:])


class FakeCloudFormation:
    def __init__(self, existing):
        self.existing = existing
        self.requests = []

    def get_paginator(self, name):
        assert name == "list_exports"
        return self

    def paginate(self):
        return [{"Exports": [{"Name": "dbops-unified-ArtifactsBucket", "Value": "fixture-artifacts"},
                             {"Name": "db-ai-ops-VpcId", "Value": "vpc-0fixture"}]}]

    def describe_stacks(self, StackName):
        if self.existing is None:
            raise ClientError({"Error": {"Code": "ValidationError",
                                         "Message": f"Stack with id {StackName} does not exist"}}, "DescribeStacks")
        return {"Stacks": [{"StackStatus": "UPDATE_COMPLETE", "Parameters": [
            {"ParameterKey": key, "ParameterValue": value} for key, value in self.existing.items()]}]}

    def validate_template(self, **request):
        self.validated = request

    def create_change_set(self, **request):
        self.requests.append(request)
        return {"Id": "fixture-change-set"}

    def describe_change_set(self, ChangeSetName):
        return {"Status": "CREATE_COMPLETE", "Changes": []}

    def describe_events(self, ChangeSetName):
        return {"OperationEvents": []}

    def execute_change_set(self, **request):
        raise AssertionError("The test never executes a change set")


class FakeSession:
    def __init__(self, existing):
        self.cloudformation = FakeCloudFormation(existing)
        self.uploads = []

    def client(self, name):
        if name == "cloudformation":
            return self.cloudformation
        fake = type("Fake" + name.title(), (), {})()
        if name == "sts":
            fake.get_caller_identity = lambda: {"Account": ACCOUNT, "Arn": ADMIN_ARN}
        elif name == "s3":
            fake.upload_file = lambda *args, **kwargs: self.uploads.append((args, kwargs))
        elif name == "ec2":
            fake.describe_vpcs = lambda VpcIds: {"Vpcs": [{"CidrBlock": "198.51.100.0/24"}]}
        elif name == "ssm":
            fake.get_parameter = lambda Name: {"Parameter": {"Value": "ami-0fixture"}}
        else:
            raise AssertionError("Unexpected AWS client: " + name)
        return fake


class DeployOptionTests(unittest.TestCase):
    EXISTING = {"EnvName": "dbops-unified", "AmiId": "ami-0existing", "EnableLab": "true", "LabGroup": "dbops-lab",
                "MfaMode": "OPTIONAL", "AllowedCidrs": "203.0.113.10/32", "InstanceType": "m5.large"}

    def run_deploy(self, existing, *options):
        session = FakeSession(existing)
        artifact = {"archive": "/nonexistent/fixture.tgz", "sha256": "a" * 64, "size": 1, "files": 1}
        with tempfile.TemporaryDirectory() as output, \
                patch.object(deploy.boto3, "Session", return_value=session), \
                patch.object(deploy.package, "build", return_value=artifact), \
                patch.object(sys, "argv", ["deploy.py", "--profile", "fixture", "--account", ACCOUNT,
                                           "--region", "ap-northeast-2", "--output", output, *options]), \
                contextlib.redirect_stdout(io.StringIO()):
            deploy.main()
            receipt = json.loads((Path(output) / "deployment.json").read_text())
        self.assertEqual(receipt["change_set"], "fixture-change-set")
        self.assertEqual(len(session.cloudformation.requests), 1)
        request = session.cloudformation.requests[0]
        # The template goes to the artifact bucket under its SHA-256 and is read from there (TemplateURL).
        text = (HERE / "console-host.json").read_text()
        key = "cloudformation/console-host/" + hashlib.sha256(text.encode()).hexdigest() + ".json"
        self.assertNotIn("TemplateBody", request)
        self.assertEqual(request["TemplateURL"], "https://fixture-artifacts.s3.ap-northeast-2.amazonaws.com/" + key)
        self.assertEqual(session.cloudformation.validated, {"TemplateURL": request["TemplateURL"]})
        self.assertIn(((str(HERE / "console-host.json"), "fixture-artifacts", key),
                       {"ExtraArgs": {"ServerSideEncryption": "AES256", "ContentType": "application/json"}}),
                      session.uploads)
        self.assertEqual(receipt["template_key"], key)
        return request

    def sent(self, request):
        values = {item["ParameterKey"]: item.get("ParameterValue") for item in request["Parameters"]}
        previous = {item["ParameterKey"] for item in request["Parameters"] if item.get("UsePreviousValue")}
        self.assertEqual(len(values), len(request["Parameters"]))
        template = json.loads((HERE / "console-host.json").read_text())
        self.assertTrue(set(values).issubset(template["Parameters"]))
        return values, previous

    def test_parameters_of_removed_features_stored_on_an_older_stack_are_not_sent(self):
        # A stack created before the lab and scenario switches were removed still stores their
        # parameters. The template no longer declares them, so naming one would fail the change set.
        for current in ("true", "false"):
            with self.subTest(current=current):
                request = self.run_deploy({**self.EXISTING, "EnableAppScenarios": current})
                values, previous = self.sent(request)
                self.assertEqual(request["ChangeSetType"], "UPDATE")
                for gone in ("EnableAppScenarios", "EnableLab", "LabGroup"):
                    self.assertNotIn(gone, values)
                # The user's MFA choice, AMI and untouched inputs are preserved.
                self.assertEqual((values["MfaMode"], values["AmiId"]), ("OPTIONAL", "ami-0existing"))
                self.assertEqual(previous, {"AllowedCidrs", "InstanceType"})

    def test_new_stack_has_no_lab_or_scenario_parameter(self):
        request = self.run_deploy(None)
        values, previous = self.sent(request)
        self.assertEqual(request["ChangeSetType"], "CREATE")
        for gone in ("EnableAppScenarios", "EnableLab", "LabGroup"):
            self.assertNotIn(gone, values)
        self.assertEqual(values["MfaMode"], "OFF")
        self.assertEqual(previous, set())

    def test_custom_domain_options_are_sent_only_when_given(self):
        arn = "arn:aws:acm:us-east-1:" + ACCOUNT + ":certificate/0123abcd-0123-4567-89ab-0123456789ab"
        given = ("--domain-name", "console.example.com", "--certificate-arn", arn)
        values, previous = self.sent(self.run_deploy(None, *given))
        self.assertEqual((values["DomainName"], values["CertificateArn"]), ("console.example.com", arn))
        # An update keeps a stored domain unless new values are given; a stack without one gets the empty default.
        stored = {**self.EXISTING, "DomainName": "console.example.com", "CertificateArn": arn}
        values, previous = self.sent(self.run_deploy(stored))
        self.assertEqual((values["DomainName"], values["CertificateArn"]), (None, None))
        self.assertTrue({"DomainName", "CertificateArn"}.issubset(previous))
        values, previous = self.sent(self.run_deploy(dict(self.EXISTING)))
        self.assertFalse({"DomainName", "CertificateArn"} & (set(values) | previous))
        values, previous = self.sent(self.run_deploy(stored, "--domain-name", "", "--certificate-arn", ""))
        self.assertEqual((values["DomainName"], values["CertificateArn"]), ("", ""))

    def test_the_lab_and_scenario_options_are_no_longer_accepted(self):
        self.assertFalse(hasattr(deploy, "app_scenarios_value") or hasattr(deploy, "lab_value"))
        for option in ("--enable-app-scenarios", "--enable-lab"):
            with self.subTest(option=option), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as raised:
                self.run_deploy(dict(self.EXISTING), option, "true")
            self.assertEqual(raised.exception.code, 2)

    def test_only_the_retired_lab_group_may_be_removed_by_an_update(self):
        def change(action, logical, kind, replacement=None):
            return {"ResourceChange": {"Action": action, "LogicalResourceId": logical, "ResourceType": kind,
                                       **({"Replacement": replacement} if replacement else {})}}

        cases = {
            "retired group": ([change("Remove", "LabUserGroup", "AWS::Cognito::UserPoolGroup")], True),
            "retired group and a modify": ([change("Remove", "LabUserGroup", "AWS::Cognito::UserPoolGroup"),
                                            change("Modify", "WebConfigParam", "AWS::SSM::Parameter", "False")], True),
            "another group": ([change("Remove", "ApproverUserGroup", "AWS::Cognito::UserPoolGroup")], False),
            "retired name replaced": ([change("Modify", "LabUserGroup", "AWS::Cognito::UserPoolGroup", "True")], False),
            "access entry replaced": ([change("Modify", "MetricsAccessEntry", "AWS::EKS::AccessEntry", "Conditional")], False),
            # The update that starts requiring the API key: new key, plan and deployment; the superseded deployment goes.
            "api key introduced": ([change("Add", "OriginApiKey", "AWS::ApiGateway::ApiKey"),
                                    change("Add", "OriginUsagePlan", "AWS::ApiGateway::UsagePlan"),
                                    change("Add", "OriginUsagePlanKey", "AWS::ApiGateway::UsagePlanKey"),
                                    change("Modify", "ProxyMethod", "AWS::ApiGateway::Method", "False"),
                                    change("Modify", "RootMethod", "AWS::ApiGateway::Method", "False"),
                                    change("Add", "ApiDeployment" + "0" * 12, "AWS::ApiGateway::Deployment"),
                                    change("Modify", "ApiStage", "AWS::ApiGateway::Stage", "False"),
                                    change("Modify", "Distribution", "AWS::CloudFront::Distribution", "False"),
                                    change("Remove", "ApiDeployment74b0a93d04e9", "AWS::ApiGateway::Deployment")], True),
            "method removed": ([change("Remove", "RootMethod", "AWS::ApiGateway::Method")], False),
        }
        for label, (changes, accepted) in cases.items():
            with self.subTest(case=label), \
                    patch.object(FakeCloudFormation, "describe_change_set",
                                 lambda self, ChangeSetName, changes=changes: {"Status": "CREATE_COMPLETE", "Changes": changes}):
                if accepted:
                    self.run_deploy(dict(self.EXISTING))
                else:
                    with self.assertRaisesRegex(SystemExit, "removes or replaces resources"):
                        self.run_deploy(dict(self.EXISTING))

if __name__ == "__main__":
    unittest.main()
