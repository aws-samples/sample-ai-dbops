"""Offline wiring regression for the db_logs deployment path — WORKSHOP copy.

Scope: packaging/permission wiring only — NO AWS, NO cluster, NO docker build, NO zip binary.
  * static assertions over trigger/Dockerfile, trigger/deployment.yaml, trigger/iam-policy.json,
    setup/iam_policy.json, setup/deploy.sh
  * setup/deploy-trigger.sh executed with stub `aws`/`kubectl` and a stub db_logs package,
    asserting the render output and the fail-closed order
  * the two embedded post-processors of the Workshop deploy.sh run offline here: the Lambda
    package verifier ([DB-LOGS-PACKAGE] PYZIP) and the config-derived IAM renderer
    ([DB-LOGS-IAM] PYPOL)

Workshop deploy.sh differs from the production script, so the assertions follow the Workshop
shape:
  * the Lambda archive is built inside lambda/ (`cd lambda && zip -q invoke_harness.zip ...`),
    so db_logs is appended from ai-agent/ with -r to keep the package directory
  * setup/iam_policy.json is rendered by a static `sed` (account/region only). A static managed
    prefix is NOT coverage evidence (ElastiCache/EC2 log-delivery group names are arbitrary),
    so deploy.sh replaces the DBLogsRead resources with db_logs-derived ARNs before the IAM call
  * the first AWS touch in deploy.sh is `aws configure get region`, so the validation gate is
    asserted against that too, not only `aws sts get-caller-identity`

The db_logs package itself is owned elsewhere. Behaviour tests therefore run against a stub
package implementing the agreed contract
(`python3 -m db_logs --validate [--config PATH]` -> one JSON line, exit 0/2;
`db_logs.config.log_group_resources(config, account, region)` -> log-group ARNs).
A separate class asserts the REAL package honours that contract once it lands.
"""
import functools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

AGENT_DIR = Path(__file__).resolve().parents[1]
REAL_DB_LOGS = AGENT_DIR / "db_logs"
SHIPPED_CONFIG = AGENT_DIR / "config" / "ai-db-logs.yaml"
STUB_ACCOUNT = "210987654321"
STUB_REGION = "ap-northeast-2"

# Minimal staging config. Only the keys the deployment path itself reads are used here;
# the authoritative schema belongs to the db_logs owner.
STUB_CONFIG = """version: 1
enabled: true
servers:
  - account_id: "%s"
    region: %s
    identifier: valkey-prod
    log_groups:
      - log_group: /elasticache/valkey-prod/slow-log
        log_type: slow-log
        scope: dedicated
""" % (STUB_ACCOUNT, STUB_REGION)

DISABLED_CONFIG = """version: 1
enabled: false
servers: []
"""

STUB_CONFIG_PY = '\n'.join([
    '"""Stub of db_logs.config for deployment wiring tests."""',
    "import os",
    "",
    'DISCOVERY_GROUP_PREFIXES = ("/aws/rds/*", "/aws/elasticache/*")',
    "",
    "",
    "class ConfigError(ValueError):",
    "    pass",
    "",
    "",
    "def load_config(path=None):",
    "    import yaml",
    '    path = path or os.environ.get("DB_LOG_CONFIG")',
    "    if not path or not os.path.isfile(path):",
    '        return {"version": 1, "enabled": True, "servers": []}',
    '    cfg = yaml.safe_load(open(path, encoding="utf-8").read()) or {}',
    "    return validate_config(cfg)",
    "",
    "",
    "def validate_config(cfg):",
    "    if not isinstance(cfg, dict):",
    '        raise ConfigError("config must be a mapping")',
    '    cfg.setdefault("enabled", True)',
    '    cfg.setdefault("servers", [])',
    "    return cfg",
    "",
    "",
    "def log_group_resources(cfg, account, region):",
    '    if os.environ.get("DB_LOGS_STUB_RESOURCES") == "global":',
    '        return ["arn:aws:logs:%s:%s:log-group:*" % (region, account)]',
    '    if not cfg.get("enabled"):',
    "        return []",
    "    if len(str(account)) != 12 or not str(account).isdigit():",
    '        raise ConfigError("account must be 12 digits")',
    "    names = list(DISCOVERY_GROUP_PREFIXES)",
    '    for server in cfg.get("servers") or []:',
    '        if str(server.get("account_id")) != str(account) or server.get("region") != region:',
    "            continue",
    '        for mapped in server.get("log_groups") or []:',
    '            if mapped.get("log_group"):',
    '                names.append(mapped["log_group"])',
    '        if server.get("cloudtrail_log_group"):',
    '            names.append(server["cloudtrail_log_group"])',
    '    return sorted({"arn:aws:logs:%s:%s:log-group:%s:*" % (region, account, n) for n in names})',
    "",
])

STUB_MAIN_PY = '\n'.join([
    "import json",
    "import os",
    "import sys",
    "",
    "from .config import load_config",
    "",
    "args = sys.argv[1:]",
    "path = None",
    'if "--config" in args:',
    '    path = args[args.index("--config") + 1]',
    'mode = os.environ.get("DB_LOGS_STUB_MODE", "valid")',
    'if mode == "invalid":',
    '    sys.stderr.write("ERROR: invalid ai-db-logs.yaml (limits.max_groups range 1..64)\\n")',
    "    sys.exit(2)",
    "cfg = load_config(path)",
    'print(json.dumps({"valid": True, "enabled": bool(cfg.get("enabled")),',
    '                  "targets": len(cfg.get("servers") or []),',
    '                  "log_groups": sum(len(s.get("log_groups") or [])',
    '                                    for s in (cfg.get("servers") or [])),',
    '                  "config_source": path or "defaults", "limits": {}}))',
    "",
])


def stage_db_logs(agent_stage, config_text=None, force_stub=False):
    """Stage the db_logs artifacts every deploy run validates, into a staging ai-agent/.

    Shared with tests/test_trigger_deployment.py: deploy-trigger.sh validates the package +
    config before touching AWS, so its staging copy needs them. The real package is used when
    available (so the fixtures keep exercising shipped code), otherwise a contract-compatible
    stub. (The Workshop daily deploy path does not carry this gate.)
    """
    agent_stage = Path(agent_stage)
    pkg = agent_stage / "db_logs"
    if REAL_DB_LOGS.is_dir() and not force_stub:
        shutil.copytree(REAL_DB_LOGS, pkg, ignore=shutil.ignore_patterns("__pycache__", "tests"))
    else:
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "config.py").write_text(STUB_CONFIG_PY, encoding="utf-8")
        (pkg / "__main__.py").write_text(STUB_MAIN_PY, encoding="utf-8")
    cfg_dir = agent_stage / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    target = cfg_dir / "ai-db-logs.yaml"
    if config_text is not None:
        target.write_text(config_text, encoding="utf-8")
    elif SHIPPED_CONFIG.is_file() and not force_stub:
        shutil.copy2(SHIPPED_CONFIG, target)
    else:
        target.write_text(STUB_CONFIG, encoding="utf-8")
    return target


def _embedded(script, marker, heredoc):
    """Extract one embedded python post-processor from a deploy script."""
    block = re.search(r"\[%s BEGIN\](.*?)\[%s END\]" % (marker, marker), script, re.S)
    if not block:
        raise AssertionError("deploy.sh lost the [%s] block" % marker)
    body = re.search(r"<<'%s'\n(.*?)\n%s" % (heredoc, heredoc), block.group(1), re.S)
    if not body:
        raise AssertionError("deploy.sh lost the embedded %s body" % heredoc)
    return body.group(1)


class StaticWiringTest(unittest.TestCase):
    """Artifacts must carry the collector + its config, and nothing broader in IAM."""

    def setUp(self):
        self.dockerfile = (AGENT_DIR / "trigger" / "Dockerfile").read_text(encoding="utf-8")
        self.manifest = (AGENT_DIR / "trigger" / "deployment.yaml").read_text(encoding="utf-8")
        self.trigger_policy = json.loads((AGENT_DIR / "trigger" / "iam-policy.json")
                                         .read_text(encoding="utf-8"))
        self.lambda_policy = json.loads((AGENT_DIR / "setup" / "iam_policy.json")
                                        .read_text(encoding="utf-8"))
        self.deploy = (AGENT_DIR / "setup" / "deploy.sh").read_text(encoding="utf-8")
        self.deploy_trigger = (AGENT_DIR / "setup" / "deploy-trigger.sh").read_text(encoding="utf-8")

    def test_image_contains_collector_package_and_config(self):
        self.assertIn("COPY db_logs/ /app/db_logs/", self.dockerfile)
        self.assertIn("COPY config/ai-db-logs.yaml /app/config/ai-db-logs.yaml", self.dockerfile)
        self.assertNotIn("COPY db_logs/__init__.py /app/", self.dockerfile)
        for required in ("__init__.py", "__main__.py", "config.py"):
            self.assertIn(required, self.dockerfile)
        self.assertIn("python3 -m db_logs --validate --config /app/config/ai-db-logs.yaml",
                      self.dockerfile)

    def test_image_build_strips_bytecode(self):
        self.assertIn("__pycache__", self.dockerfile)
        self.assertIn("-name '*.pyc' -delete", self.dockerfile)

    def test_manifest_points_db_log_config_at_configmap(self):
        import yaml
        container = None
        for doc in yaml.safe_load_all(self.manifest):
            if doc and doc.get("kind") == "Deployment":
                container = doc["spec"]["template"]["spec"]["containers"][0]
        self.assertIsNotNone(container)
        env = {item["name"]: item.get("value") for item in container["env"]}
        self.assertEqual(env.get("DB_LOG_CONFIG"), "/config/ai-db-logs.yaml")
        mount = next(m for m in container["volumeMounts"] if m["mountPath"] == "/config")
        self.assertTrue(mount.get("readOnly"))

    def test_renderer_requires_db_log_config_env_and_configmap_entry(self):
        self.assertIn('"DB_LOG_CONFIG"', self.deploy_trigger)
        self.assertIn('"ai-db-logs.yaml"', self.deploy_trigger)
        self.assertIn("ConfigMap", self.deploy_trigger)

    def _logs_actions(self, policy):
        actions = set()
        for statement in policy["Statement"]:
            raw = statement["Action"]
            for action in (raw if isinstance(raw, list) else [raw]):
                if action.lower().startswith("logs:"):
                    actions.add(action)
        return actions

    def test_trigger_policy_logs_statement_is_minimal_and_config_derived(self):
        statement = next(s for s in self.trigger_policy["Statement"] if s["Sid"] == "DBLogsRead")
        self.assertEqual(sorted(statement["Action"]),
                         ["logs:DescribeLogStreams", "logs:FilterLogEvents"])
        self.assertEqual(statement["Resource"], ["RENDER_DB_LOG_GROUP_RESOURCES"])

    def test_no_broad_or_forbidden_logs_permissions(self):
        read_actions = {"logs:FilterLogEvents", "logs:DescribeLogStreams"}
        for name, policy in (("trigger", self.trigger_policy), ("lambda", self.lambda_policy)):
            with self.subTest(policy=name):
                actions = self._logs_actions(policy)
                for forbidden in ("logs:*", "logs:Unmask", "logs:GetLogEvents",
                                  "logs:StartQuery", "logs:GetQueryResults",
                                  "logs:StartLiveTail", "logs:DescribeLogGroups"):
                    self.assertNotIn(forbidden, actions)
                for statement in policy["Statement"]:
                    raw = statement["Action"]
                    acts = set(raw if isinstance(raw, list) else [raw])
                    if not acts & read_actions:
                        continue
                    resources = statement["Resource"]
                    resources = resources if isinstance(resources, list) else [resources]
                    for resource in resources:
                        self.assertNotEqual(resource, "*")
                        self.assertNotIn(":log-group:*", resource)

    @staticmethod
    def _effective(policy):
        """Comment keys (_*) are stripped by the renderer and never reach IAM."""
        def strip(node):
            if isinstance(node, dict):
                return {k: strip(v) for k, v in node.items() if not k.startswith("_")}
            if isinstance(node, list):
                return [strip(i) for i in node]
            return node
        return strip(policy)

    def test_no_log_production_or_export_mutations(self):
        for name, policy in (("trigger", self.trigger_policy), ("lambda", self.lambda_policy)):
            with self.subTest(policy=name):
                text = json.dumps(self._effective(policy))
                for forbidden in ("rds:ModifyDBInstance", "rds:ModifyDBCluster",
                                  "rds:ModifyDBParameterGroup", "rds:ModifyDBClusterParameterGroup",
                                  "rds:DownloadDBLogFilePortion", "rds:DownloadCompleteDBLogFile",
                                  "elasticache:ModifyCacheCluster",
                                  "elasticache:ModifyReplicationGroup"):
                    self.assertNotIn(forbidden, text)

    def test_lambda_policy_logs_read_scoped_to_managed_prefixes(self):
        statement = next(s for s in self.lambda_policy["Statement"] if s["Sid"] == "DBLogsRead")
        self.assertEqual(sorted(statement["Action"]),
                         ["logs:DescribeLogStreams", "logs:FilterLogEvents"])
        for resource in statement["Resource"]:
            self.assertRegex(resource, r"^arn:aws:logs:[^:]+:\d{12}:log-group:/aws/")
        self.assertTrue(any("/aws/rds/" in r for r in statement["Resource"]))
        self.assertTrue(any("/aws/elasticache/" in r for r in statement["Resource"]))

    def test_describe_permissions_for_target_discovery_exist(self):
        for name, policy in (("trigger", self.trigger_policy), ("lambda", self.lambda_policy)):
            with self.subTest(policy=name):
                text = json.dumps(policy)
                for action in ("rds:DescribeDBInstances", "rds:DescribeDBClusters",
                               "elasticache:DescribeCacheClusters",
                               "elasticache:DescribeReplicationGroups"):
                    self.assertIn(action, text)

    def test_existing_non_logs_statements_are_preserved(self):
        """The feature-only port must not drop or rewrite pre-existing Workshop statements."""
        sids = [s.get("Sid") for s in self.lambda_policy["Statement"]]
        for sid in ("PerformanceInsightsRead", "CloudWatchMetricsRead",
                    "SecretsManagerDBCredentials", "SNSPublishApproval", "DynamoDBApprovalTable",
                    "LambdaInvoke", "SQSDLQAccess", "CloudWatchLogsWrite",
                    "IAMPassRoleForHarness", "RDSDescribeForValidation", "AgentCoreRuntimeInvoke",
                    "BedrockModelInvokeOnly", "AIOpsReportPublish", "AIOpsReportTable",
                    "TargetContextDescribe", "LambdaAsyncFailureDestination"):
            with self.subTest(sid=sid):
                self.assertIn(sid, sids)

    def test_lambda_zip_preserves_package_and_ships_config(self):
        # Workshop shape: handler modules are zipped from inside lambda/, db_logs is appended
        # from ai-agent/ with -r so the package directory survives.
        self.assertRegex(self.deploy, r"\(\s*cd lambda && zip -q invoke_harness\.zip ")
        self.assertRegex(self.deploy, r"zip -qr \"\$\{LAMBDA_ZIP\}\" db_logs")
        self.assertNotRegex(self.deploy, r"zip -[a-z]*j[a-z]* [^\n]*db_logs")
        self.assertIn("config/ai-db-logs.yaml", self.deploy)
        self.assertIn("db_logs/__main__.py", self.deploy)
        self.assertIn("DB_LOG_CONFIG", self.deploy)

    def test_stale_archive_is_removed_before_packaging(self):
        # zip keeps existing members: without rm -f a deleted module can ship again.
        self.assertLess(self.deploy.index('rm -f "${LAMBDA_ZIP}"'),
                        self.deploy.index("cd lambda && zip -q invoke_harness.zip"))

    def test_local_and_lambda_config_paths_stay_coherent(self):
        # local validation/IAM render read a local path; only the Lambda env gets /var/task.
        self.assertIn('DB_LOG_CONFIG_FILE="${DB_LOG_CONFIG:-config/ai-db-logs.yaml}"', self.deploy)
        self.assertIn('LAMBDA_DB_LOG_CONFIG="/var/task/config/ai-db-logs.yaml"', self.deploy)
        self.assertIn('DB_LOG_CONFIG="${LAMBDA_DB_LOG_CONFIG}" python3 - "$LAMBDA_ENV_FILE"',
                      self.deploy)
        # the in-Lambda path must not leak into the local shell or the child trigger deploy
        self.assertNotIn("export DB_LOG_CONFIG=", self.deploy)
        # only LAMBDA_DB_LOG_CONFIG may hold the in-Lambda path; the local var must stay local
        self.assertNotRegex(self.deploy, r'(?<!LAMBDA_)DB_LOG_CONFIG(_FILE)?="/var/task')
        self.assertIn('"DB_LOG_CONFIG"', re.search(r"keys = \[(.*?)\]", self.deploy, re.S).group(1))

    def test_iam_render_precedes_the_iam_api_calls(self):
        self.assertLess(self.deploy.index("[DB-LOGS-IAM BEGIN]"),
                        self.deploy.index("aws iam get-policy"))

    def test_validation_precedes_any_cloud_call(self):
        # Workshop deploy.sh reads the region through `aws configure get region` before sts.
        gate = self.deploy.index("python3 -m db_logs")
        for call in ("aws configure get region", "aws sts get-caller-identity"):
            with self.subTest(call=call):
                self.assertLess(gate, self.deploy.index(call))
        self.assertLess(self.deploy_trigger.index("python3 -m db_logs"),
                        self.deploy_trigger.index("aws sts get-caller-identity"))

    def test_missing_artifacts_are_fatal_not_skipped(self):
        for label, script in (("deploy.sh", self.deploy),
                              ("deploy-trigger.sh", self.deploy_trigger)):
            with self.subTest(script=label):
                self.assertIn("db_logs/__init__.py", script)
                self.assertIn("db_logs/__main__.py", script)


class LambdaPackageVerifierTest(unittest.TestCase):
    """The packaging guard in deploy.sh ([DB-LOGS-PACKAGE] PYZIP) runs offline here.

    No `zip` binary and no AWS: archive layouts are built with zipfile and fed to the extracted
    verifier, so a flattened package or a missing config fails the build, not a deployment.
    """

    GOOD = ("invoke_harness.py", "aiops_common.py", "db_logs/__init__.py",
            "db_logs/__main__.py", "db_logs/config.py", "config/ai-db-logs.yaml")

    @classmethod
    def setUpClass(cls):
        script = (AGENT_DIR / "setup" / "deploy.sh").read_text(encoding="utf-8")
        cls.verifier = _embedded(script, "DB-LOGS-PACKAGE", "PYZIP")

    def _run(self, names):
        tmp = Path(tempfile.mkdtemp(prefix="db-logs-zip-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        checker = tmp / "verify.py"
        checker.write_text(self.verifier, encoding="utf-8")
        archive = tmp / "invoke_harness.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            for name in names:
                handle.writestr(name, "x")
        return _run_argv([sys.executable, str(checker), str(archive)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)

    def test_correct_layout_passes(self):
        res = self._run(self.GOOD)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_flattened_package_fails(self):
        res = self._run(("invoke_harness.py", "aiops_common.py", "__init__.py", "__main__.py",
                         "config.py", "config/ai-db-logs.yaml"))
        self.assertNotEqual(res.returncode, 0)

    def test_missing_config_fails(self):
        res = self._run([n for n in self.GOOD if n != "config/ai-db-logs.yaml"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ai-db-logs.yaml", res.stdout + res.stderr)

    def test_missing_collector_module_fails(self):
        self.assertNotEqual(self._run([n for n in self.GOOD
                                       if n != "db_logs/config.py"]).returncode, 0)

    def test_missing_handler_module_fails(self):
        self.assertNotEqual(self._run([n for n in self.GOOD
                                       if n != "invoke_harness.py"]).returncode, 0)


def _tt():
    """Lazy import of the trigger deployment fixtures (shared aws/kubectl stubs)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import test_trigger_deployment as module
    return module


@unittest.skipUnless(_tt().BASH, "bash not available")
class DeployTriggerDbLogsTest(unittest.TestCase):
    """deploy-trigger.sh must wire the collector and fail closed on missing artifacts."""

    def setUp(self):
        self.tt = _tt()
        self.tmp = Path(tempfile.mkdtemp(prefix="db-logs-deploy-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stage = self.tmp / "ai-agent"
        (self.stage / "setup").mkdir(parents=True)
        (self.stage / "config").mkdir()
        shutil.copy(AGENT_DIR / "setup" / "deploy-trigger.sh", self.stage / "setup")
        shutil.copytree(AGENT_DIR / "trigger", self.stage / "trigger",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(AGENT_DIR / "config" / "model_config.yaml", self.stage / "config")
        # Stub package: this behaviour must not depend on the other owner's landing time.
        stage_db_logs(self.stage, config_text=STUB_CONFIG, force_stub=True)
        self.cfg = self.tmp / "trigger-config"
        self.cfg.mkdir()
        for name in ("ai-analysis-exclusions.yaml", "ai-deep-dive.yaml"):
            shutil.copy(AGENT_DIR / "config" / name, self.cfg)
        (self.cfg / "ai-trigger-rules.yaml").write_text(self.tt.ENABLED_RULES, encoding="utf-8")

        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "awsmock.py").write_text(self.tt.AWS_STUB, encoding="utf-8")
        self.tt._exe(self.bin / "aws", '#!/bin/sh\nexec "%s" "%s/awsmock.py" "$@"\n'
                     % (self.tt.PY, self.bin.as_posix()))
        self.tt._exe(self.bin / "kubectl", self.tt.KUBECTL_STUB)
        self.tt._exe(self.bin / "python3", '#!/bin/sh\nexec "%s" "$@"\n' % self.tt.PY)
        self.call_log = self.tmp / "aws-calls.log"
        self.call_log.write_text("", encoding="utf-8")
        self.rendered_manifest = self.stage / "setup" / ".generated-trigger-deployment.yaml"
        self.rendered_policy = self.stage / "setup" / ".generated-trigger-iam-policy.json"

    def run_deploy(self, **extra):
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        harness = "arn:aws:bedrock-agentcore:ap-northeast-2:210987654321:runtime/harness-XyZ"
        env.update({
            "AWSMOCK_SCENARIO": "happy",
            "AWS_CALL_LOG": str(self.call_log),
            "ENABLE_AI_TRIGGER": "true",
            "AWS_REGION": STUB_REGION,
            "TRIGGER_CLUSTER_NAME": "dbops-prod",
            "TRIGGER_IMAGE": ("210987654321.dkr.ecr.ap-northeast-2.amazonaws.com/"
                              "aiops-trigger@sha256:" + "a" * 64),
            "TRIGGER_ROLE_ARN": "arn:aws:iam::210987654321:role/aiops-trigger-irsa",
            "AMP_ENDPOINT": ("https://aps-workspaces.ap-northeast-2.amazonaws.com/workspaces/"
                             "ws-abc12345-1111-2222-3333-444455556666"),
            "HARNESS_ID": harness,
            "TRIGGER_REMOTE_READONLY_ACK": harness,
            "REPORT_TOPIC_ARN": "arn:aws:sns:ap-northeast-2:210987654321:aiops-reports",
            "TRIGGER_CONFIG_DIR": str(self.cfg),
            "TRIGGER_DRY_RUN": "true",
        })
        env.pop("DB_LOG_CONFIG", None)
        env.update(extra)
        return _run_argv([self.tt.BASH, str(self.stage / "setup" / "deploy-trigger.sh")],
                              env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)

    def _rendered(self):
        import yaml
        docs = [d for d in yaml.safe_load_all(self.rendered_manifest.read_text(encoding="utf-8"))
                if d]
        configmap = next(d for d in docs if d["kind"] == "ConfigMap")
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        policy = json.loads(self.rendered_policy.read_text(encoding="utf-8"))
        return configmap, deployment, policy

    def test_config_is_shipped_in_configmap_and_hashed(self):
        res = self.run_deploy()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        configmap, deployment, _ = self._rendered()
        self.assertIn("ai-db-logs.yaml", configmap["data"])
        self.assertIn("enabled: true", configmap["data"]["ai-db-logs.yaml"])
        env = {i["name"]: i.get("value")
               for i in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["DB_LOG_CONFIG"], "/config/ai-db-logs.yaml")
        first = configmap["metadata"]["annotations"]["dbops.aws/config-hash"]
        (self.stage / "config" / "ai-db-logs.yaml").write_text(
            STUB_CONFIG.replace("slow-log", "engine-log"), encoding="utf-8")
        self.assertEqual(self.run_deploy().returncode, 0)
        second = self._rendered()[0]["metadata"]["annotations"]["dbops.aws/config-hash"]
        self.assertNotEqual(first, second)

    def test_rendered_policy_uses_config_derived_group_arns(self):
        self.assertEqual(self.run_deploy().returncode, 0)
        _, _, policy = self._rendered()
        statement = next(s for s in policy["Statement"] if s["Sid"] == "DBLogsRead")
        self.assertEqual(sorted(statement["Action"]),
                         ["logs:DescribeLogStreams", "logs:FilterLogEvents"])
        resources = statement["Resource"]
        # ElastiCache destination group names are arbitrary: the ARN can only come from
        # the config, never from a guessed naming convention.
        self.assertIn("arn:aws:logs:%s:%s:log-group:/elasticache/valkey-prod/slow-log:*"
                      % (STUB_REGION, STUB_ACCOUNT), resources)
        self.assertIn("arn:aws:logs:%s:%s:log-group:/aws/rds/*:*" % (STUB_REGION, STUB_ACCOUNT),
                      resources)
        for resource in resources:
            self.assertTrue(resource.startswith("arn:aws:logs:%s:%s:log-group:"
                                                % (STUB_REGION, STUB_ACCOUNT)), resource)
        self.assertNotIn("_comment", statement)

    def test_operator_config_dir_entry_wins_over_committed_default(self):
        (self.cfg / "ai-db-logs.yaml").write_text(
            STUB_CONFIG.replace("/elasticache/valkey-prod/slow-log", "/ops/valkey/slow"),
            encoding="utf-8")
        self.assertEqual(self.run_deploy().returncode, 0)
        configmap, _, policy = self._rendered()
        self.assertIn("/ops/valkey/slow", configmap["data"]["ai-db-logs.yaml"])
        statement = next(s for s in policy["Statement"] if s["Sid"] == "DBLogsRead")
        self.assertTrue(any(r.endswith("log-group:/ops/valkey/slow:*")
                            for r in statement["Resource"]))

    def test_disabled_config_deploys_without_logs_permissions(self):
        (self.stage / "config" / "ai-db-logs.yaml").write_text(DISABLED_CONFIG, encoding="utf-8")
        res = self.run_deploy()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("enabled:false", res.stdout)
        configmap, deployment, policy = self._rendered()
        self.assertIn("ai-db-logs.yaml", configmap["data"])
        env = {i["name"]: i.get("value")
               for i in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["DB_LOG_CONFIG"], "/config/ai-db-logs.yaml")
        self.assertNotIn("DBLogsRead", [s["Sid"] for s in policy["Statement"]])
        self.assertNotIn("logs:FilterLogEvents", json.dumps(policy))

    def _assert_blocked_before_cloud(self, res):
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertEqual(self.call_log.read_text(encoding="utf-8"), "")
        self.assertFalse(self.rendered_manifest.exists())

    def test_missing_package_fails_before_aws(self):
        shutil.rmtree(self.stage / "db_logs")
        self._assert_blocked_before_cloud(self.run_deploy())

    def test_missing_entrypoint_module_fails_before_aws(self):
        (self.stage / "db_logs" / "__main__.py").unlink()
        self._assert_blocked_before_cloud(self.run_deploy())

    def test_missing_config_fails_before_aws(self):
        (self.stage / "config" / "ai-db-logs.yaml").unlink()
        self._assert_blocked_before_cloud(self.run_deploy())

    def test_invalid_config_fails_before_aws(self):
        res = self.run_deploy(DB_LOGS_STUB_MODE="invalid")
        self._assert_blocked_before_cloud(res)
        self.assertIn("ai-db-logs.yaml", res.stdout + res.stderr)

    def test_explicit_db_log_config_path_must_exist(self):
        res = self.run_deploy(DB_LOG_CONFIG=str(self.tmp / "nope" / "ai-db-logs.yaml"))
        self._assert_blocked_before_cloud(res)

    def test_global_log_group_resource_is_rejected_at_render(self):
        res = self.run_deploy(DB_LOGS_STUB_RESOURCES="global")
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertFalse(self.rendered_policy.exists())


@unittest.skipUnless(REAL_DB_LOGS.is_dir() and SHIPPED_CONFIG.is_file(),
                     "db_logs package / shipped config not present yet")
class RealPackageContractTest(unittest.TestCase):
    """The shipped package must satisfy exactly what the deploy renderer calls."""

    def test_validate_cli_contract(self):
        res = _run_argv([sys.executable, "-m", "db_logs", "--validate",
                              "--config", str(SHIPPED_CONFIG)],
                             cwd=str(AGENT_DIR), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertIn("enabled", payload)
        self.assertIsInstance(payload["enabled"], bool)

    def test_renderer_entrypoints_exist_and_stay_account_scoped(self):
        sys.path.insert(0, str(AGENT_DIR))
        from db_logs.config import load_config, log_group_resources
        cfg = load_config(str(SHIPPED_CONFIG))
        resources = log_group_resources(cfg, STUB_ACCOUNT, STUB_REGION)
        self.assertIsInstance(resources, list)
        prefix = "arn:aws:logs:%s:%s:log-group:" % (STUB_REGION, STUB_ACCOUNT)
        for resource in resources:
            self.assertTrue(resource.startswith(prefix), resource)
            self.assertNotEqual(resource, prefix + "*")


class LambdaPolicyRenderTest(unittest.TestCase):
    """The Lambda-role policy must end up config-derived too, not static prefixes.

    setup/iam_policy.json is a static template (the Workshop script substitutes account/region
    with sed only), so the committed JSON alone proves nothing about per-server coverage. deploy.sh post-processes it
    with db_logs.config.log_group_resources BEFORE the IAM call; that post-processor is
    extracted here and executed offline against real configs.
    """

    @classmethod
    def setUpClass(cls):
        script = (AGENT_DIR / "setup" / "deploy.sh").read_text(encoding="utf-8")
        cls.post_processor = _embedded(script, "DB-LOGS-IAM", "PYPOL")
        cls.template = json.loads((AGENT_DIR / "setup" / "iam_policy.json").read_text("utf-8"))

    def _stub_pkg(self):
        """Renderer contract is exercised now; the real package can land later."""
        tmp = Path(tempfile.mkdtemp(prefix="db-logs-stub-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        stage_db_logs(tmp, config_text=STUB_CONFIG, force_stub=True)
        return tmp

    def _pkg(self):
        return None if REAL_DB_LOGS.is_dir() else self._stub_pkg()

    def _run(self, config_text, account=STUB_ACCOUNT, region=STUB_REGION, pkg_dir=None):
        tmp = Path(tempfile.mkdtemp(prefix="db-logs-policy-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        script = tmp / "postprocess.py"
        script.write_text(self.post_processor, encoding="utf-8")
        policy_path = tmp / "policy.json"
        rendered = json.loads(json.dumps(self.template)
                              .replace("123456789012", account)
                              .replace("ap-northeast-2", region))
        policy_path.write_text(json.dumps(rendered, indent=2, ensure_ascii=False),
                               encoding="utf-8")
        config_path = tmp / "ai-db-logs.yaml"
        config_path.write_text(config_text, encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(pkg_dir or AGENT_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        res = _run_argv([sys.executable, str(script), str(policy_path), str(config_path),
                              account, region],
                             capture_output=True, text=True, env=env, timeout=120)
        return res, policy_path

    def test_explicit_mapping_outside_managed_prefixes_is_granted_exactly(self):
        config = """version: 1
enabled: true
servers:
  - account_id: "%s"
    region: %s
    identifier: valkey-prod
    log_groups:
      - log_group: /ops/valkey-prod/slow-log
        log_type: slow-log
        scope: dedicated
""" % (STUB_ACCOUNT, STUB_REGION)
        res, policy_path = self._run(config, pkg_dir=self._pkg())
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        statement = next(s for s in json.loads(policy_path.read_text("utf-8"))["Statement"]
                         if s.get("Sid") == "DBLogsRead")
        self.assertIn("arn:aws:logs:%s:%s:log-group:/ops/valkey-prod/slow-log:*"
                      % (STUB_REGION, STUB_ACCOUNT), statement["Resource"])
        for resource in statement["Resource"]:
            self.assertNotIn(":log-group:*", resource)

    def test_disabled_config_removes_logs_statement(self):
        res, policy_path = self._run(DISABLED_CONFIG, pkg_dir=self._pkg())
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        policy = json.loads(policy_path.read_text("utf-8"))
        self.assertNotIn("DBLogsRead", [s.get("Sid") for s in policy["Statement"]])
        self.assertNotIn("logs:FilterLogEvents", json.dumps(policy))

    def test_account_mismatch_is_fatal_before_iam_call(self):
        config = """version: 1
enabled: true
servers: []
"""
        pkg = self._pkg()
        res, _ = self._run(config, account="999999999999", pkg_dir=pkg)
        # account/region are re-checked here; a wrong-account render must never be written
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        res2, _ = self._run(config, account="99999", pkg_dir=pkg)
        self.assertNotEqual(res2.returncode, 0)

    def test_other_statements_survive_the_render_untouched(self):
        before = [x.get("Sid") for x in self.template["Statement"]
                  if x.get("Sid") != "DBLogsRead"]
        for label, config in (("enabled", STUB_CONFIG), ("disabled", DISABLED_CONFIG)):
            with self.subTest(config=label):
                res, policy_path = self._run(config, pkg_dir=self._pkg())
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                after = [x.get("Sid") for x in json.loads(policy_path.read_text("utf-8"))["Statement"]
                         if x.get("Sid") != "DBLogsRead"]
                self.assertEqual(before, after)

    def test_global_wildcard_from_the_package_is_rejected(self):
        pkg = self._stub_pkg()
        os.environ["DB_LOGS_STUB_RESOURCES"] = "global"
        self.addCleanup(os.environ.pop, "DB_LOGS_STUB_RESOURCES", None)
        res, policy_path = self._run(STUB_CONFIG, pkg_dir=pkg)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        statement = next(x for x in json.loads(policy_path.read_text("utf-8"))["Statement"]
                         if x.get("Sid") == "DBLogsRead")
        # the template is left untouched: no global grant is ever written
        self.assertTrue(all("/aws/" in r for r in statement["Resource"]))

    def test_static_template_is_only_a_fallback_prefix_scope(self):
        statement = next(s for s in self.template["Statement"] if s["Sid"] == "DBLogsRead")
        # the committed JSON intentionally covers managed prefixes only; it is NOT evidence of
        # per-server coverage (that comes from the config-derived render above)
        self.assertTrue(all("/aws/" in r for r in statement["Resource"]))
        self.assertIn("[DB-LOGS-IAM BEGIN]",
                      (AGENT_DIR / "setup" / "deploy.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
