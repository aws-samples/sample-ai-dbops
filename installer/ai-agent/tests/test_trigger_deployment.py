"""Offline regression test for setup/deploy-trigger.sh (no AWS/cluster access).

bash + stub `aws`/`kubectl` only. Everything runs in a staging copy of ai-agent/ so the
committed repo (and the real .trigger-deployed marker) is never touched.

Covered contracts:
  * DEFAULT endpoint first: GetAgentRuntimeEndpoint(endpointName=DEFAULT) -> liveVersion,
    then GetAgentRuntime(agentRuntimeVersion=liveVersion). Must match trigger/runtime.py.
  * Any endpoint/runtime lookup failure or unstable endpoint hard-fails (never a warning).
  * IAM simulation covers GetAgentRuntime and GetAgentRuntimeEndpoint.
  * The deployment marker is written BEFORE kubectl apply (partial apply must stay traceable),
    and a failed rollout exits non-zero with rollout=failed recorded.
"""
import functools
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

AGENT_DIR = Path(__file__).resolve().parents[1]
PY = sys.executable.replace("\\", "/")


def _find_bash():
    found = shutil.which("bash")
    if found:
        return found
    for candidate in (r"C:\Program Files\Git\bin\bash.exe",
                      os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\bin\bash.exe")):
        if Path(candidate).is_file():
            return candidate
    return None


BASH = _find_bash()

AWS_STUB = r"""
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["AWS_CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(" ".join(argv) + "\n")
ACC = "210987654321"
REG = "ap-northeast-2"
ISS = "https://oidc.eks.%s.amazonaws.com/id/EXAMPLEOIDC1111" % REG
HOST = ISS.split("://")[1]
EP = "https://ABCDEF0123456789.gr7.%s.eks.amazonaws.com" % REG
SCENARIO = os.environ.get("AWSMOCK_SCENARIO", "happy")


def out(obj):
    print(obj if isinstance(obj, str) else json.dumps(obj))
    sys.exit(0)


def not_found(op):
    sys.stderr.write("An error occurred (ResourceNotFoundException) when calling the %s "
                     "operation: not found\n" % op)
    sys.exit(254)


key = (argv[0], argv[1]) if len(argv) > 1 else (argv[0], "")
if key == ("sts", "get-caller-identity"):
    out(ACC)
if key == ("eks", "describe-cluster"):
    out({"cluster": {"name": "dbops-prod", "endpoint": EP,
                     "identity": {"oidc": {"issuer": ISS}}}})
if key == ("amp", "describe-workspace"):
    out("ACTIVE")
if key == ("sns", "get-topic-attributes"):
    out({"Attributes": {}})
if key == ("iam", "get-role"):
    out({"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow",
        "Principal": {"Federated": "arn:aws:iam::%s:oidc-provider/%s" % (ACC, HOST)},
        "Action": "sts:AssumeRoleWithWebIdentity",
        "Condition": {"StringEquals": {
            "%s:aud" % HOST: "sts.amazonaws.com",
            "%s:sub" % HOST: "system:serviceaccount:db-monitoring:ai-trigger-sa"}}}]})
if key == ("iam", "simulate-principal-policy"):
    out("allowed")
if key == ("bedrock-agentcore-control", "get-agent-runtime-endpoint"):
    if SCENARIO == "endpoint_denied":
        sys.stderr.write("An error occurred (AccessDeniedException) when calling the "
                         "GetAgentRuntimeEndpoint operation\n")
        sys.exit(254)
    if SCENARIO == "endpoint_updating":
        out({"status": "UPDATING", "liveVersion": "3", "targetVersion": "4"})
    if SCENARIO == "version_shift":
        out({"status": "READY", "liveVersion": "3", "targetVersion": "4"})
    out({"status": "READY", "liveVersion": "3"})
if key == ("bedrock-agentcore-control", "get-agent-runtime"):
    if SCENARIO == "runtime_denied":
        sys.stderr.write("An error occurred (AccessDeniedException) when calling the "
                         "GetAgentRuntime operation\n")
        sys.exit(254)
    mode = {"mode_absent": None, "mode_execute": "auto_execute"}.get(SCENARIO, "report_only")
    env = {} if mode is None else {"OPERATION_MODE": mode}
    if SCENARIO == "model_mismatch":
        env["PRIMARY_MODEL_ID"] = "anthropic.different-model"
    out({"agentRuntimeArn": "arn", "environmentVariables": env})
if key == ("lambda", "get-function-configuration"):
    if SCENARIO == "legacy_open":
        out({"Environment": {"Variables": {"AI_TRIGGER_POLICY_REQUIRED": "false"}}})
    not_found("GetFunctionConfiguration")
if key == ("events", "describe-rule"):
    if SCENARIO == "legacy_rule_enabled":
        out("ENABLED")
    not_found("DescribeRule")
sys.stderr.write("UNMOCKED aws call: %s\n" % argv)
sys.exit(97)
"""

KUBECTL_STUB = r"""#!/bin/sh
case "$1 $2" in
  "config view") echo "https://ABCDEF0123456789.gr7.ap-northeast-2.eks.amazonaws.com" ;;
  "get namespace"|"get storageclass") exit 0 ;;
  "get pvc") exit 1 ;;
  "apply -f")
    case " $* " in *" --dry-run=server "*) exit 0 ;; esac
    [ "${KUBECTL_APPLY_FAIL:-0}" = "1" ] && { echo "mock apply failure" >&2; exit 1; }
    echo "deployment.apps/ai-trigger configured" ;;
  "rollout status")
    [ "${KUBECTL_ROLLOUT_FAIL:-0}" = "1" ] && { echo "mock rollout timeout" >&2; exit 1; }
    echo "successfully rolled out" ;;
  *) echo "UNMOCKED kubectl: $*" >&2; exit 97 ;;
esac
"""

ENABLED_RULES = """version: 1
enabled: true
poll_seconds: 5
ingestion_delay_seconds: 30
targets:
  - server_id: "210987654321/ap-northeast-2/regression-db-1"
    db_identifier: regression-db-1
    context_selector: '{instance="regression-db-1"}'
    metrics:
      - id: qps
        query: 'sum(rate(mysql_global_status_queries{instance="regression-db-1"}[1m]))'
        timestamp_query: 'min(timestamp(mysql_global_status_queries{instance="regression-db-1"}))'
        max_age_seconds: 120
        comparison: previous_1m_average
        rule:
          min: 100
          absolute: 5000
          increase_percent: 30
          decrease_percent: 30
          cooldown_seconds: 3600
          max: 8000
"""


def _exe(path, text):
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipUnless(BASH, "bash not available")
class DeployTriggerOfflineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="trigger-deploy-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stage = self.tmp / "ai-agent"
        (self.stage / "setup").mkdir(parents=True)
        (self.stage / "config").mkdir()
        shutil.copy(AGENT_DIR / "setup" / "deploy-trigger.sh", self.stage / "setup")
        shutil.copytree(AGENT_DIR / "trigger", self.stage / "trigger",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(AGENT_DIR / "config" / "model_config.yaml", self.stage / "config")
        # deploy-trigger.sh validates the db_logs collector package + ai-db-logs.yaml before
        # any AWS call, so the staging copy must carry them (see test_db_logs_deployment.py).
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_db_logs_deployment import stage_db_logs
        stage_db_logs(self.stage)
        # Operator-style separate config dir (committed defaults stay disabled).
        self.cfg = self.tmp / "trigger-config"
        self.cfg.mkdir()
        for name in ("ai-analysis-exclusions.yaml", "ai-deep-dive.yaml"):
            shutil.copy(AGENT_DIR / "config" / name, self.cfg)
        (self.cfg / "ai-trigger-rules.yaml").write_text(ENABLED_RULES, encoding="utf-8")

        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "awsmock.py").write_text(AWS_STUB, encoding="utf-8")
        _exe(self.bin / "aws",
             '#!/bin/sh\nexec "%s" "%s/awsmock.py" "$@"\n' % (PY, self.bin.as_posix()))
        _exe(self.bin / "kubectl", KUBECTL_STUB)
        _exe(self.bin / "python3", '#!/bin/sh\nexec "%s" "$@"\n' % PY)
        self.call_log = self.tmp / "aws-calls.log"
        self.call_log.write_text("", encoding="utf-8")
        self.marker = self.stage / "setup" / ".trigger-deployed"

    def run_deploy(self, scenario="happy", dry_run="true", **extra):
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        harness = "arn:aws:bedrock-agentcore:ap-northeast-2:210987654321:runtime/harness-XyZ"
        env.update({
            "AWSMOCK_SCENARIO": scenario,
            "AWS_CALL_LOG": str(self.call_log),
            "ENABLE_AI_TRIGGER": "true",
            "AWS_REGION": "ap-northeast-2",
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
            "TRIGGER_DRY_RUN": dry_run,
            # 호스트 로케일이 cp949 여도 스크립트의 UTF-8 출력이 깨지지 않게 한다(배포 대상은 리눅스/UTF-8).
            "PYTHONIOENCODING": "utf-8",
        })
        env.update(extra)
        return _run_argv([BASH, str(self.stage / "setup" / "deploy-trigger.sh")],
                              env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=600)

    def test_dry_run_endpoint_first_contract(self):
        res = self.run_deploy()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.call_log.read_text(encoding="utf-8")
        self.assertIn("get-agent-runtime-endpoint --agent-runtime-id harness-XyZ "
                      "--endpoint-name DEFAULT", calls)
        # The runtime config must be read for exactly the version DEFAULT serves.
        self.assertIn("get-agent-runtime --agent-runtime-id harness-XyZ --agent-runtime-version 3",
                      calls)
        self.assertIn("liveVersion=3", res.stdout)
        self.assertIn("OPERATION_MODE=report_only", res.stdout)
        self.assertFalse(self.marker.exists())

    def test_remote_model_mismatch_blocks_deployment(self):
        res = self.run_deploy(scenario="model_mismatch")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("PRIMARY_MODEL_ID", res.stderr)
        self.assertFalse(self.marker.exists())

    def test_invalid_cross_review_limits_block_before_aws(self):
        for extra in ({"CROSS_REVIEW_MAX_ROUNDS": "4"}, {"CROSS_REVIEW_MAX_TOKENS": "255"},
                      {"CROSS_REVIEW_MAX_TOKENS": "8193"}, {"CROSS_REVIEW_MAX_TOKENS": "02000"}):
            with self.subTest(extra=extra):
                self.call_log.write_text("", encoding="utf-8")
                res = self.run_deploy(**extra)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(self.call_log.read_text(encoding="utf-8"), "")

    def test_lambda_layer_and_function_use_same_abi(self):
        script = (AGENT_DIR / "setup" / "deploy.sh").read_text(encoding="utf-8")
        self.assertIn("--python-version 3.12", script)
        self.assertIn("--compatible-runtimes python3.12", script)
        self.assertIn("--compatible-architectures x86_64", script)
        self.assertNotIn("--runtime python3.11", script)
        self.assertEqual(script.count("--runtime python3.12"), 2)
        self.assertEqual(script.count("--architectures x86_64"), 2)
        self.assertNotIn('pip install -r "${REQ_LAYER}" -t "${LAYER_DIR}" --quiet;', script)

    def test_iam_simulation_includes_runtime_describe_actions(self):
        self.run_deploy()
        calls = self.call_log.read_text(encoding="utf-8")
        self.assertIn("bedrock-agentcore:GetAgentRuntime", calls)
        self.assertIn("bedrock-agentcore:GetAgentRuntimeEndpoint", calls)
        self.assertIn("runtime-endpoint/DEFAULT", calls)

    def test_endpoint_lookup_failure_hard_fails(self):
        res = self.run_deploy(scenario="endpoint_denied")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("DEFAULT", res.stderr)
        self.assertNotIn("--agent-runtime-version", self.call_log.read_text(encoding="utf-8"))

    def test_unstable_endpoint_hard_fails(self):
        for scenario in ("endpoint_updating", "version_shift"):
            with self.subTest(scenario=scenario):
                self.call_log.write_text("", encoding="utf-8")
                res = self.run_deploy(scenario=scenario)
                self.assertNotEqual(res.returncode, 0)
                self.assertNotIn("--agent-runtime-version",
                                 self.call_log.read_text(encoding="utf-8"))

    def test_runtime_mode_must_be_explicit_report_only(self):
        for scenario in ("mode_absent", "mode_execute", "runtime_denied"):
            with self.subTest(scenario=scenario):
                res = self.run_deploy(scenario=scenario)
                self.assertNotEqual(res.returncode, 0, res.stdout)
                self.assertFalse(self.marker.exists())

    def test_legacy_dispatch_cannot_be_overridden(self):
        res = self.run_deploy(scenario="legacy_open", TRIGGER_ALLOW_LEGACY_DISPATCH="true")
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertNotIn("get-agent-runtime-endpoint", self.call_log.read_text(encoding="utf-8"))

    def test_enabled_legacy_rule_cannot_be_overridden(self):
        res = self.run_deploy(scenario="legacy_rule_enabled", TRIGGER_ALLOW_LEGACY_DISPATCH="true")
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertNotIn("get-agent-runtime-endpoint", self.call_log.read_text(encoding="utf-8"))

    def test_marker_written_before_apply(self):
        res = self.run_deploy(dry_run="false", KUBECTL_APPLY_FAIL="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(self.marker.exists(), "marker must survive a partially applied manifest")
        marker = self.marker.read_text(encoding="utf-8")
        self.assertIn("state_pvc=ai-trigger-state", marker)
        self.assertIn("rollout=unknown", marker)

    def test_failed_rollout_exits_nonzero(self):
        res = self.run_deploy(dry_run="false", KUBECTL_ROLLOUT_FAIL="1")
        self.assertNotEqual(res.returncode, 0, "a failed rollout must not report success")
        marker = self.marker.read_text(encoding="utf-8")
        self.assertIn("rollout=failed", marker)
        self.assertIn("harness_live_version=3", marker)

    def test_successful_rollout_records_ok(self):
        res = self.run_deploy(dry_run="false")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("rollout=ok", self.marker.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
