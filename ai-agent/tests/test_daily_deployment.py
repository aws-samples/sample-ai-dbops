"""Offline regression test for setup/deploy-daily.sh (no AWS/cluster/docker access).

bash + stub `aws`/`kubectl` only. Everything runs in a staging copy of ai-agent/ so the
committed repo (and any real .daily-deployed marker) is never touched.

INTERIM NOTE: daily/{config,service,store,runtime}.py are owned by the daily-core thread and
daily/{collectors,adapters}.py + daily/queries/* by the collectors thread. Where those files are
not present yet this test stages a stub `daily.service --validate` that emits the agreed contract
JSON, so the deployment script is exercised against the contract rather than a moving target.
When the real modules land, RealValidateContractTest below starts running automatically.

Covered contracts:
  * ENABLE_AI_DAILY unset/!=true is a silent skip (exit 0), independent of Tier 1.
  * DAILY_OFFLINE_VALIDATE=true needs no aws/kubectl at all; the committed OFF default
    (enabled:false, 0 targets) still exits 0 and reports "deploy not possible".
  * An OFF config can never be deployed online (no bypass flag).
  * Snapshot bucket/prefix/KMS key and the SNS topic come from ai-daily.yaml via --validate;
    a conflicting env var is a hard failure (drift), never a fallback.
  * Strict input validation: digest-pinned image, region/account consistency, prefix shape,
    DNS-1123 k8s names, no placeholder values.
  * Engine-dependent IAM: DynamoDB and ElastiCache statements/simulations only when the
    config actually uses them; SQL Server needs an explicit ODBC-driver ack.
  * The deployment marker is written BEFORE kubectl apply (a partial apply must stay traceable),
    and a failed rollout exits non-zero with rollout=failed recorded.
  * daily/Dockerfile COPY lines cover every module and runtime asset present under daily/.
"""
import functools
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

import yaml

# Secrets Manager 이름/접두사 참조(자격증명 아님)
REGRESSION_SM_NAME = "dbops/daily/regression-db-1"
WILDCARD_SM_PREFIX = "dbops/*"
DAILY_SM_PREFIX = "dbops/daily/"


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

AGENT_DIR = Path(__file__).resolve().parents[1]
PY = sys.executable.replace("\\", "/")

ACCOUNT = "210987654321"
REGION = "ap-northeast-2"
IMAGE = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/aiops-daily@sha256:" + "a" * 64
ROLE = f"arn:aws:iam::{ACCOUNT}:role/aiops-daily-irsa"
TOPIC = f"arn:aws:sns:{REGION}:{ACCOUNT}:aiops-reports"
KMS = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/1111aaaa-2222-3333-4444-555566667777"
BUCKET = "dbops-daily-snapshots"
PREFIX = "daily/snapshots"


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

# Stub `daily.service --validate`: reads the staged ai-daily.yaml and emits the contract JSON.
# Deliberately does no network/DB work, mirroring the agreed offline guarantee.
SERVICE_STUB = r'''
import json, os, sys
import yaml

args = sys.argv[1:]
cfg_dir = None
validate = False
for i, a in enumerate(args):
    if a == "--config":
        cfg_dir = args[i + 1]
    elif a == "--validate":
        validate = True
if cfg_dir is None:
    sys.exit("stub: --config required")
if os.environ.get("DAILY_STUB_INVALID") == "1":
    sys.stderr.write("stub: config invalid (forced)\n")
    sys.exit(2)
cfg = yaml.safe_load(open(os.path.join(cfg_dir, "ai-daily.yaml"), encoding="utf-8")) or {}
if not validate:
    sys.exit("stub: run mode not exercised offline")
servers = []
engines, sources = [], []
for s in (cfg.get("servers") or []):
    servers.append({"server_id": s.get("server_id"), "run_at": s.get("run_at"),
                    "timezone": s.get("timezone")})
    if s.get("engine") and s["engine"] not in engines:
        engines.append(s["engine"])
    src = (s.get("options") or {}).get("valkey_source")
    if src and src not in sources:
        sources.append(src)
storage = cfg.get("storage") or {}
run_ats = {s["run_at"] for s in servers if s.get("run_at")}
tzs = {s["timezone"] for s in servers if s.get("timezone")}
out = {
    "valid": True,
    "enabled": bool(cfg.get("enabled")),
    "targets": len(servers) if cfg.get("enabled") else 0,
    "run_at": run_ats.pop() if len(run_ats) == 1 else None,
    "timezone": tzs.pop() if len(tzs) == 1 else None,
    "servers": servers,
    "snapshot_bucket": storage.get("bucket"),
    "snapshot_prefix": storage.get("prefix"),
    "snapshot_kms_key_arn": storage.get("kms_key_arn"),
    "report_topic_arn": (cfg.get("notifications") or {}).get("topic_arn"),
}
if os.environ.get("DAILY_STUB_NO_ENGINES") != "1":
    out["engines"] = engines
    out["valkey_sources"] = sources
if os.environ.get("DAILY_STUB_NO_OPTIONS_KEYS") != "1":
    checked = os.environ.get("DAILY_STUB_OPTIONS_CHECKED", "true") == "true"
    out["options_checked"] = checked
    out["option_errors"] = json.loads(os.environ.get("DAILY_STUB_OPTION_ERRORS", "[]"))
    if not checked:
        out["options_skip_reason"] = "stub: collectors import unavailable"
print(json.dumps(out))
'''

AWS_STUB = r'''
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
JOINED = " ".join(argv)


def out(obj):
    print(obj if isinstance(obj, str) else json.dumps(obj))
    sys.exit(0)


key = (argv[0], argv[1]) if len(argv) > 1 else (argv[0], "")
if key == ("sts", "get-caller-identity"):
    out(ACC)
if key == ("s3api", "head-bucket"):
    if SCENARIO == "no_bucket":
        sys.stderr.write("An error occurred (404) when calling the HeadBucket operation\n")
        sys.exit(254)
    out("")
if key == ("kms", "describe-key"):
    out("PendingDeletion" if SCENARIO == "key_disabled" else "Enabled")
if key == ("sns", "get-topic-attributes"):
    out({"Attributes": {}})
if key == ("eks", "describe-cluster"):
    out({"cluster": {"name": "dbops-prod", "endpoint": EP,
                     "identity": {"oidc": {"issuer": ISS}}}})
if key == ("iam", "get-role"):
    if SCENARIO == "trust_other_sa":
        sub = "system:serviceaccount:db-monitoring:someone-else"
    else:
        sub = "system:serviceaccount:db-monitoring:ai-daily-sa"
    out({"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow",
        "Principal": {"Federated": "arn:aws:iam::%s:oidc-provider/%s" % (ACC, HOST)},
        "Action": "sts:AssumeRoleWithWebIdentity",
        "Condition": {"StringEquals": {
            "%s:aud" % HOST: "sts.amazonaws.com",
            "%s:sub" % HOST: sub}}}]})
if key == ("iam", "simulate-principal-policy"):
    forbidden = "rds:ModifyDBInstance" in JOINED or "bedrock:InvokeModel" in JOINED
    if forbidden:
        out("allowed" if SCENARIO == "role_too_broad" else "implicitDeny")
    if SCENARIO == "sim_denied" and "s3:PutObject" in JOINED:
        out("implicitDeny")
    if SCENARIO == "sim_denied_elasticache" and "elasticache:" in JOINED:
        out("implicitDeny")
    out("allowed")
sys.stderr.write("UNMOCKED aws call: %s\n" % argv)
sys.exit(97)
'''

KUBECTL_STUB = """#!/bin/sh
case "$1 $2" in
  "config view") echo "https://ABCDEF0123456789.gr7.ap-northeast-2.eks.amazonaws.com" ;;
  "get namespace"|"get storageclass") exit 0 ;;
  "get pvc") exit 1 ;;
  "get configmap")
    [ "${KUBECTL_NO_CA_CM:-0}" = "1" ] && exit 1
    exit 0 ;;
  "apply -f")
    case " $* " in *" --dry-run=server "*) exit 0 ;; esac
    [ "${KUBECTL_APPLY_FAIL:-0}" = "1" ] && { echo "mock apply failure" >&2; exit 1; }
    echo "deployment.apps/ai-daily configured" ;;
  "rollout status")
    [ "${KUBECTL_ROLLOUT_FAIL:-0}" = "1" ] && { echo "mock rollout timeout" >&2; exit 1; }
    echo "successfully rolled out" ;;
  *) echo "UNMOCKED kubectl: $*" >&2; exit 97 ;;
esac
"""

OFF_CONFIG = """version: 1
# Committed default: OFF. The offline validation path must still succeed on this file.
enabled: false
servers: []
"""


def default_options(engine):
    """Minimum per-engine options the real daily.config/collectors require."""
    if engine == "dynamodb":
        return {"tables": ["regression-table"]}
    if engine == "valkey":
        return {"valkey_source": "elasticache", "replication_group_id": "regression-valkey"}
    return {"databases": ["appdb"], "tls_ca_bundle": "/etc/db-ca/rds-ca.pem"}


def enabled_config(engine="mysql", run_at="03:30", timezone="Asia/Seoul",
                   bucket=BUCKET, prefix=PREFIX, kms=KMS, topic=TOPIC, options=None):
    doc = {
        "version": 1,
        "enabled": True,
        "storage": {"bucket": bucket, "prefix": prefix, "kms_key_arn": kms},
        "notifications": {"topic_arn": topic},
        "servers": [{"server_id": f"{ACCOUNT}/{REGION}/regression-db-1",
                     "db_identifier": "regression-db-1",
                     "enabled": True,
                     "region": REGION,
                     "secret_id": REGRESSION_SM_NAME,
                     "engine": engine, "run_at": run_at, "timezone": timezone,
                     "options": options if options is not None else default_options(engine)}],
    }
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def _exe(path, text):
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def make_stage(root: Path, config_text: str, cloud_tools=True, real_daily=False):
    """Build a throwaway ai-agent tree with stub aws/kubectl/python3 on PATH."""
    agent = root / "ai-agent"
    (agent / "setup").mkdir(parents=True)
    shutil.copy2(AGENT_DIR / "setup" / "deploy-daily.sh", agent / "setup" / "deploy-daily.sh")
    (agent / "config").mkdir()
    (agent / "config" / "ai-daily.yaml").write_text(config_text, encoding="utf-8", newline="\n")

    if real_daily:
        shutil.copytree(AGENT_DIR / "daily", agent / "daily",
                        ignore=shutil.ignore_patterns("__pycache__"))
    else:
        (agent / "daily").mkdir()
        (agent / "daily" / "__init__.py").write_text("", encoding="utf-8")
        (agent / "daily" / "service.py").write_text(SERVICE_STUB, encoding="utf-8", newline="\n")
    # Renderer inputs: the committed manifest/policy templates always come from the repo.
    for template in ("deployment.yaml", "iam-policy.json"):
        shutil.copy2(AGENT_DIR / "daily" / template, agent / "daily" / template)

    (root / "aws_stub.py").write_text(AWS_STUB, encoding="utf-8", newline="\n")
    bindir = root / "bin"
    bindir.mkdir()
    # A minimal PATH keeps the host's real aws/kubectl out of the test.
    _exe(bindir / "python3", f'#!/bin/sh\nexec "{PY}" "$@"\n')
    if cloud_tools:
        _exe(bindir / "aws", f'#!/bin/sh\nexec "{PY}" "{(root / "aws_stub.py").as_posix()}" "$@"\n')
        _exe(bindir / "kubectl", KUBECTL_STUB)

    env = {
        "PATH": f"{bindir.as_posix()}:/usr/bin:/bin",
        "HOME": root.as_posix(),
        "TMPDIR": root.as_posix(),
        "LANG": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        # Windows test hosts only: stop MSYS from rewriting POSIX paths we pass as env values
        # (the deployed script runs on Linux, where these variables are inert).
        "MSYS2_ENV_CONV_EXCL": "DAILY_TLS_CA_MOUNT_DIR;DAILY_TLS_CA_MOUNT_PATH",
        "AWS_CALL_LOG": (root / "aws-calls.log").as_posix(),
        "ENABLE_AI_DAILY": "true",
        "AWS_REGION": REGION,
        "DAILY_IMAGE": IMAGE,
        "DAILY_ROLE_ARN": ROLE,
        "DAILY_CLUSTER_NAME": "dbops-prod",
    }
    for passthrough in ("SYSTEMROOT", "WINDIR", "COMSPEC", "USERPROFILE", "LOCALAPPDATA"):
        if os.environ.get(passthrough):
            env[passthrough] = os.environ[passthrough]
    return agent, env


@unittest.skipIf(BASH is None, "bash not available")
class DailyDeployBase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="daily-deploy-")
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def stage(self, config_text, **kwargs):
        self.agent, self.env = make_stage(self.root, config_text, **kwargs)
        return self.agent, self.env

    def run_deploy(self, **overrides):
        env = dict(self.env)
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        proc = _run_argv(
            [BASH, (self.agent / "setup" / "deploy-daily.sh").as_posix()],
            cwd=self.agent.as_posix(), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=600)
        return proc

    # helpers -----------------------------------------------------------
    @property
    def manifest(self):
        return self.agent / "setup" / ".generated-daily-deployment.yaml"

    @property
    def policy(self):
        return self.agent / "setup" / ".generated-daily-iam-policy.json"

    @property
    def marker(self):
        return self.agent / "setup" / ".daily-deployed"

    def aws_calls(self):
        log = self.root / "aws-calls.log"
        return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []

    def assert_failed(self, proc, needle):
        both = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, f"expected failure, got 0:\n{both}")
        self.assertIn(needle, both)

    def assert_ok(self, proc):
        self.assertEqual(proc.returncode, 0, f"expected success:\n{proc.stdout}\n{proc.stderr}")

    def docs(self):
        return list(yaml.safe_load_all(self.manifest.read_text(encoding="utf-8")))

    def kind(self, kind):
        found = [d for d in self.docs() if d and d.get("kind") == kind]
        self.assertEqual(len(found), 1, f"expected exactly one {kind}")
        return found[0]


class GateAndOfflineTest(DailyDeployBase):
    def test_disabled_gate_is_a_silent_skip(self):
        self.stage(OFF_CONFIG, cloud_tools=False)
        for value in (None, "false", "TRUE", "1"):
            proc = self.run_deploy(ENABLE_AI_DAILY=value)
            self.assert_ok(proc)
            self.assertIn("ENABLE_AI_DAILY != true", proc.stdout)
            self.assertFalse(self.manifest.exists())
            self.assertFalse(self.marker.exists())

    def test_off_config_validates_offline_without_aws_or_kubectl(self):
        self.stage(OFF_CONFIG, cloud_tools=False)
        proc = self.run_deploy(DAILY_OFFLINE_VALIDATE="true",
                               DAILY_IMAGE=None, DAILY_ROLE_ARN=None,
                               DAILY_CLUSTER_NAME=None, AWS_REGION=None)
        self.assert_ok(proc)
        self.assertIn("DAILY 는 현재 OFF", proc.stdout)
        self.assertEqual(self.aws_calls(), [])
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.marker.exists())

    def test_off_config_cannot_be_deployed_online(self):
        self.stage(OFF_CONFIG)
        proc = self.run_deploy()
        self.assert_failed(proc, "CrashLoopBackOff")
        self.assertEqual(self.aws_calls(), [])
        self.assertFalse(self.marker.exists())

    def test_invalid_config_stops_before_any_cloud_call(self):
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_STUB_INVALID="1")
        self.assert_failed(proc, "daily 설정 검증 실패")
        self.assertEqual(self.aws_calls(), [])

    def test_missing_run_at_is_rejected(self):
        self.stage(enabled_config(run_at=None))
        proc = self.run_deploy(DAILY_OFFLINE_VALIDATE="true")
        self.assert_failed(proc, "run_at/timezone 이 명시되지 않은 대상")

    def test_unverified_options_block_online_deploy_but_pass_offline(self):
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_STUB_OPTIONS_CHECKED="false")
        self.assert_failed(proc, "options_checked=false")
        self.assertIn("DAILY_SKIP_OPTIONS_CHECK", proc.stdout + proc.stderr)
        self.assertEqual(self.aws_calls(), [])

        self.setUp()
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_STUB_OPTIONS_CHECKED="false",
                               DAILY_SKIP_OPTIONS_CHECK="true", DAILY_DRY_RUN="true")
        self.assert_ok(proc)
        self.assertIn("options 교차확인 생략", proc.stdout)

        self.setUp()
        self.stage(enabled_config(), cloud_tools=False)
        proc = self.run_deploy(DAILY_STUB_OPTIONS_CHECKED="false",
                               DAILY_OFFLINE_VALIDATE="true", DAILY_CLUSTER_NAME=None)
        self.assert_ok(proc)
        self.assertIn("options 교차확인 생략", proc.stdout)

    def test_reported_option_errors_stop_the_deploy(self):
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_STUB_OPTION_ERRORS=json.dumps(
            [{"server_id": "regression-db-1", "error": "options.databases: unknown key"}]))
        self.assert_failed(proc, "options 교차확인에서 오류")
        self.assertEqual(self.aws_calls(), [])

    def test_service_without_options_keys_is_reported_not_blocked(self):
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_STUB_NO_OPTIONS_KEYS="1", DAILY_DRY_RUN="true")
        self.assert_ok(proc)
        self.assertIn("options_checked 를 보고하지 않습니다", proc.stdout)

    def test_offline_render_is_complete_and_makes_no_cloud_call(self):
        self.stage(enabled_config(), cloud_tools=False)
        proc = self.run_deploy(DAILY_OFFLINE_VALIDATE="true", DAILY_CLUSTER_NAME=None)
        self.assert_ok(proc)
        self.assertIn("오프라인 검증 완료", proc.stdout)
        self.assertEqual(self.aws_calls(), [])
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.manifest.is_file() and self.policy.is_file())

        dep = self.kind("Deployment")
        self.assertEqual(dep["spec"]["replicas"], 1)
        self.assertEqual(dep["spec"]["strategy"]["type"], "Recreate")
        container = dep["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["image"], IMAGE)
        envmap = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(envmap["DAILY_SNAPSHOT_SSE"], "aws:kms")
        self.assertEqual(envmap["DAILY_SNAPSHOT_BUCKET"], BUCKET)
        self.assertEqual(envmap["DAILY_SNAPSHOT_PREFIX"], PREFIX)
        self.assertEqual(envmap["REPORT_TOPIC_ARN"], TOPIC)
        self.assertEqual(envmap["DAILY_STATE_DIR"], "/state")
        state_mount = [m for m in container["volumeMounts"] if m["mountPath"] == "/state"]
        self.assertEqual(len(state_mount), 1)
        self.assertFalse(state_mount[0].get("readOnly", False))
        state_volume = [v for v in dep["spec"]["template"]["spec"]["volumes"]
                        if v["name"] == state_mount[0]["name"]][0]
        self.assertEqual(state_volume["persistentVolumeClaim"]["claimName"], "ai-daily-state")
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])

        pvc = self.kind("PersistentVolumeClaim")
        self.assertEqual(pvc["metadata"]["name"], "ai-daily-state")
        self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteOnce"])

        sa = self.kind("ServiceAccount")
        self.assertEqual(sa["metadata"]["name"], "ai-daily-sa")
        self.assertEqual(sa["metadata"]["annotations"]["eks.amazonaws.com/role-arn"], ROLE)

        cm = self.kind("ConfigMap")
        self.assertIn("ai-daily.yaml", cm["data"])
        self.assertIn("enabled: true", cm["data"]["ai-daily.yaml"])

        actions = set()
        for st in json.loads(self.policy.read_text(encoding="utf-8"))["Statement"]:
            acts = st["Action"]
            actions.update(acts if isinstance(acts, list) else [acts])
        self.assertLessEqual({"s3:PutObject", "s3:GetObject", "s3:DeleteObject",
                              "kms:GenerateDataKey", "kms:Decrypt", "sns:Publish"}, actions)
        for forbidden in ("s3:PutBucketLifecycleConfiguration", "s3:ListBucket",
                          "rds:ModifyDBInstance", "bedrock:InvokeModel", "kms:ScheduleKeyDeletion"):
            self.assertNotIn(forbidden, actions)
        self.assertFalse([a for a in actions if a.startswith(("rds:", "bedrock:", "aps:"))])


class StrictInputTest(DailyDeployBase):
    """Every rejection must happen before the cluster is touched."""

    CASES = [
        ("mutable image tag", {"DAILY_IMAGE": f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/aiops-daily:latest"},
         "불변 다이제스트"),
        ("placeholder account", {"DAILY_ROLE_ARN": "arn:aws:iam::123456789012:role/aiops-daily-irsa"},
         "예시/미기입"),
        ("malformed role arn", {"DAILY_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:user/someone"},
         "DAILY_ROLE_ARN 형식"),
        ("bad region", {"AWS_REGION": "ap_northeast_2"}, "AWS_REGION 형식"),
        ("trigger service account", {"DAILY_SERVICE_ACCOUNT": "ai-trigger-sa"}, "ai-trigger-sa"),
        ("non DNS-1123 namespace", {"DAILY_NAMESPACE": "DB_Monitoring"}, "DNS-1123"),
        ("bad storage size", {"DAILY_STATE_STORAGE": "10GB"}, "DAILY_STATE_STORAGE 형식"),
        ("wildcard secret prefix", {"DAILY_DB_SECRET_PREFIX": WILDCARD_SM_PREFIX}, "DAILY_DB_SECRET_PREFIX 형식"),
        ("unknown valkey source", {"DAILY_VALKEY_SOURCE": "memcached"}, "DAILY_VALKEY_SOURCE"),
        ("bucket env drift", {"DAILY_SNAPSHOT_BUCKET": "some-other-bucket"}, "드리프트"),
        ("topic env drift", {"REPORT_TOPIC_ARN": f"arn:aws:sns:{REGION}:{ACCOUNT}:other"}, "드리프트"),
    ]

    def test_rejected_inputs(self):
        for name, overrides, needle in self.CASES:
            with self.subTest(name):
                self.setUp()
                self.stage(enabled_config())
                proc = self.run_deploy(**overrides)
                self.assert_failed(proc, needle)
                self.assertEqual(self.aws_calls(), [], f"{name}: cloud call before validation")
                self.assertFalse(self.marker.exists())

    CONFIG_CASES = [
        ("prefix with ..", {"prefix": "daily/../snapshots"}, "'..'"),
        ("prefix double slash", {"prefix": "daily//snapshots"}, "storage.prefix"),
        ("prefix trailing slash", {"prefix": "daily/snapshots/"}, "storage.prefix"),
        ("absolute prefix", {"prefix": "/daily"}, "storage.prefix 형식"),
        ("kms alias", {"kms": f"arn:aws:kms:{REGION}:{ACCOUNT}:alias/snapshots"}, "kms_key_arn"),
        ("cross region topic", {"topic": f"arn:aws:sns:us-east-1:{ACCOUNT}:aiops-reports"}, "리전이"),
        ("cross account kms", {"kms": "arn:aws:kms:%s:%s:key/1111aaaa-2222-3333-4444-555566667777"
                                      % (REGION, "909090909090")}, "계정이"),
        ("missing bucket", {"bucket": None}, "storage.bucket 이 선언되지 않았습니다"),
        ("missing topic", {"topic": None}, "notifications.topic_arn 이 선언되지 않았습니다"),
    ]

    def test_rejected_config_values(self):
        for name, kwargs, needle in self.CONFIG_CASES:
            with self.subTest(name):
                self.setUp()
                self.stage(enabled_config(**kwargs))
                proc = self.run_deploy()
                self.assert_failed(proc, needle)
                self.assertEqual(self.aws_calls(), [])


class EngineScopedPermissionTest(DailyDeployBase):
    def _sim_actions(self):
        actions = []
        for line in self.aws_calls():
            if line.startswith("iam simulate-principal-policy"):
                parts = line.split()
                actions.append(parts[parts.index("--action-names") + 1])
        return actions

    def _policy_actions(self):
        actions = set()
        for st in json.loads(self.policy.read_text(encoding="utf-8"))["Statement"]:
            acts = st["Action"]
            actions.update(acts if isinstance(acts, list) else [acts])
        return actions

    def test_mysql_only_has_no_dynamodb_or_elasticache_scope(self):
        self.stage(enabled_config(engine="mysql"))
        self.assert_ok(self.run_deploy(DAILY_DRY_RUN="true"))
        actions = self._sim_actions()
        self.assertIn("s3:PutObject", actions)
        self.assertIn("s3:GetObject", actions)
        self.assertIn("sns:Publish", actions)
        self.assertIn("rds:ModifyDBInstance", actions)
        self.assertIn("bedrock:InvokeModel", actions)
        self.assertFalse([a for a in actions if a.startswith(("dynamodb:", "elasticache:"))])
        self.assertFalse([a for a in self._policy_actions() if a.startswith(("dynamodb:", "elasticache:"))])
        self.assertNotIn("secretsmanager:GetSecretValue", actions)

    def test_secret_prefix_adds_only_get_secret_value(self):
        self.stage(enabled_config(engine="mysql"))
        self.assert_ok(self.run_deploy(DAILY_DRY_RUN="true", DAILY_DB_SECRET_PREFIX=DAILY_SM_PREFIX))
        self.assertIn("secretsmanager:GetSecretValue", self._sim_actions())
        secret_actions = [a for a in self._policy_actions() if a.startswith("secretsmanager:")]
        self.assertEqual(secret_actions, ["secretsmanager:GetSecretValue"])

    def test_dynamodb_target_adds_account_level_reads(self):
        self.stage(enabled_config(engine="dynamodb"))
        self.assert_ok(self.run_deploy(DAILY_DRY_RUN="true"))
        for action in ("dynamodb:DescribeTable", "dynamodb:DescribeLimits", "dynamodb:ListTables"):
            self.assertIn(action, self._sim_actions())
        self.assertLessEqual({"dynamodb:DescribeLimits", "dynamodb:ListTables"}, self._policy_actions())

    def test_dynamodb_flag_without_dynamodb_target_is_rejected(self):
        self.stage(enabled_config(engine="mysql"))
        proc = self.run_deploy(DAILY_DYNAMODB_METADATA="true")
        self.assert_failed(proc, "DynamoDB 대상이 없습니다")

    def test_elasticache_valkey_adds_control_plane_reads(self):
        self.stage(enabled_config(engine="valkey", options={"valkey_source": "elasticache"}))
        self.assert_ok(self.run_deploy(DAILY_DRY_RUN="true"))
        sims = self._sim_actions()
        self.assertIn("elasticache:DescribeCacheParameters", sims)
        self.assertIn("elasticache:DescribeUsers", sims)
        self.assertLessEqual({"elasticache:DescribeCacheClusters", "elasticache:DescribeUsers"},
                             self._policy_actions())

    def test_redis_protocol_valkey_needs_no_aws_read(self):
        self.stage(enabled_config(engine="valkey", options={"valkey_source": "redis_protocol"}))
        self.assert_ok(self.run_deploy(DAILY_DRY_RUN="true"))
        self.assertFalse([a for a in self._sim_actions() if a.startswith("elasticache:")])
        self.assertFalse([a for a in self._policy_actions() if a.startswith("elasticache:")])

    def test_sqlserver_requires_explicit_odbc_acknowledgement(self):
        self.stage(enabled_config(engine="sqlserver"))
        proc = self.run_deploy()
        self.assert_failed(proc, "DAILY_SQLSERVER_ODBC_ACK")
        self.assertIn("WITH_SQLSERVER=true", proc.stdout + proc.stderr)

        self.setUp()
        self.stage(enabled_config(engine="sqlserver"))
        proc = self.run_deploy(DAILY_SQLSERVER_ODBC_ACK="yes", DAILY_DRY_RUN="true")
        self.assert_failed(proc, "DAILY_SQLSERVER_ODBC_ACK")

        self.setUp()
        self.stage(enabled_config(engine="sqlserver"))
        self.assert_ok(self.run_deploy(DAILY_SQLSERVER_ODBC_ACK=IMAGE, DAILY_DRY_RUN="true"))

    def test_operator_flags_used_when_validate_omits_engines(self):
        self.stage(enabled_config(engine="dynamodb"))
        self.assert_ok(self.run_deploy(DAILY_DRY_RUN="true", DAILY_STUB_NO_ENGINES="1",
                                       DAILY_DYNAMODB_METADATA="true"))
        self.assertIn("dynamodb:DescribeLimits", self._sim_actions())


class CloudPreflightTest(DailyDeployBase):
    def setUp(self):
        super().setUp()
        self.stage(enabled_config())

    def test_happy_path_dry_run_touches_nothing(self):
        proc = self.run_deploy(DAILY_DRY_RUN="true")
        self.assert_ok(proc)
        self.assertIn("DAILY_DRY_RUN=true", proc.stdout)
        self.assertFalse(self.marker.exists())
        calls = " | ".join(self.aws_calls())
        for expected in ("sts get-caller-identity", "s3api head-bucket", "kms describe-key",
                         "sns get-topic-attributes", "eks describe-cluster", "iam get-role"):
            self.assertIn(expected, calls)
        self.assertNotIn("create", calls)
        self.assertNotIn("put-", calls)

    def test_scenarios(self):
        cases = [
            ("no_bucket", "스냅샷 버킷을 확인할 수 없습니다"),
            ("key_disabled", "KMS 키 상태가 Enabled"),
            ("trust_other_sa", "신뢰관계가"),
            ("sim_denied", "권한이 없습니다"),
            ("role_too_broad", "DB 변경·LLM 호출을 하지 않습니다"),
        ]
        for scenario, needle in cases:
            with self.subTest(scenario):
                self.setUp()
                proc = self.run_deploy(AWSMOCK_SCENARIO=scenario, DAILY_DRY_RUN="true")
                self.assert_failed(proc, needle)
                self.assertFalse(self.marker.exists())

    def test_iam_simulation_can_be_skipped_but_is_reported(self):
        proc = self.run_deploy(AWSMOCK_SCENARIO="sim_denied", DAILY_DRY_RUN="true",
                               DAILY_SKIP_IAM_SIMULATION="true")
        self.assert_ok(proc)
        self.assertIn("IAM 시뮬레이션 생략", proc.stdout)


class ApplyAndMarkerTest(DailyDeployBase):
    def setUp(self):
        super().setUp()
        self.stage(enabled_config())

    def _marker_map(self):
        self.assertTrue(self.marker.is_file(), "marker missing")
        out = {}
        for line in self.marker.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                out[key] = value
        return out

    def test_marker_is_written_before_apply_and_survives_apply_failure(self):
        proc = self.run_deploy(KUBECTL_APPLY_FAIL="1")
        self.assert_failed(proc, "kubectl apply 실패")
        marker = self._marker_map()
        self.assertEqual(marker["rollout"], "unknown")
        self.assertEqual(marker["state_pvc"], "ai-daily-state")
        self.assertEqual(marker["deployment"], "ai-daily")
        self.assertEqual(marker["image"], IMAGE)
        self.assertEqual(marker["snapshot_bucket"], BUCKET)
        self.assertNotIn("rollout_checked_at", marker)
        self.assertNotIn("secret", self.marker.read_text(encoding="utf-8").lower())

    def test_failed_rollout_is_recorded_and_fails_the_deploy(self):
        proc = self.run_deploy(KUBECTL_ROLLOUT_FAIL="1")
        self.assert_failed(proc, "롤아웃이 완료되지 않았습니다")
        marker = self._marker_map()
        self.assertEqual(marker["rollout"], "failed")
        self.assertIn("rollout_checked_at", marker)

    def test_successful_apply_records_rollout_ok(self):
        proc = self.run_deploy()
        self.assert_ok(proc)
        marker = self._marker_map()
        self.assertEqual(marker["rollout"], "ok")
        self.assertEqual(marker["targets"], "1")
        self.assertTrue(marker["config_hash"])
        self.assertIn("DAILY 서비스 배포 완료", proc.stdout)
        self.assertIn("HPA", proc.stdout)

    def test_rerun_is_idempotent_and_keeps_the_state_pvc(self):
        self.assert_ok(self.run_deploy())
        first = self._marker_map()["config_hash"]
        proc = self.run_deploy()
        self.assert_ok(proc)
        self.assertEqual(self._marker_map()["config_hash"], first)
        joined = " ".join(self.aws_calls())
        self.assertNotIn("delete", joined)

    def test_config_change_changes_the_config_hash(self):
        self.assert_ok(self.run_deploy())
        first = self._marker_map()["config_hash"]
        (self.agent / "config" / "ai-daily.yaml").write_text(
            enabled_config(run_at="04:15"), encoding="utf-8", newline="\n")
        self.assert_ok(self.run_deploy())
        self.assertNotEqual(self._marker_map()["config_hash"], first)


class CleanupGuardTest(DailyDeployBase):
    def _guard(self, marker=False, config_text=None):
        self.stage(config_text if config_text is not None else OFF_CONFIG, cloud_tools=False)
        shutil.copy2(AGENT_DIR / "setup" / "daily-cleanup-guard.sh",
                     self.agent / "setup" / "daily-cleanup-guard.sh")
        if marker:
            self.marker.write_text("rollout=ok\n", encoding="utf-8")
        caller = self.agent / "setup" / "caller.sh"
        caller.write_text(
            '#!/bin/bash\nset -e\nsource "$(dirname "$0")/daily-cleanup-guard.sh"\n'
            'echo CLEANUP_PROCEEDED\n', encoding="utf-8", newline="\n")
        return _run_argv([BASH, caller.as_posix()], cwd=self.agent.as_posix(),
                              env=self.env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)

    def test_marker_blocks_cleanup(self):
        proc = self._guard(marker=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("DAILY deployment marker exists", proc.stderr)
        self.assertNotIn("CLEANUP_PROCEEDED", proc.stdout)

    def test_enabled_config_blocks_cleanup(self):
        proc = self._guard(config_text=enabled_config())
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("CLEANUP_PROCEEDED", proc.stdout)

    def test_disabled_and_undeployed_allows_cleanup(self):
        proc = self._guard()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("CLEANUP_PROCEEDED", proc.stdout)


class TlsCaMountTest(DailyDeployBase):
    """options.tls_ca_bundle needs a real file in the pod; the mount is the supported path."""

    def _dep(self):
        return self.kind("Deployment")

    def test_without_ca_configmap_no_dangling_volume_is_rendered(self):
        self.stage(enabled_config(), cloud_tools=False)
        proc = self.run_deploy(DAILY_OFFLINE_VALIDATE="true", DAILY_CLUSTER_NAME=None)
        self.assert_ok(proc)
        self.assertIn("DB TLS CA ConfigMap 미지정", proc.stdout)
        spec = self._dep()["spec"]["template"]["spec"]
        names = {v["name"] for v in spec["volumes"]}
        self.assertNotIn("db-ca", names)
        mounts = {m["name"] for m in spec["containers"][0]["volumeMounts"]}
        self.assertEqual(mounts, names)

    def test_ca_configmap_is_mounted_read_only_and_verified_on_the_cluster(self):
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_TLS_CA_CONFIGMAP="db-ca-bundle", DAILY_DRY_RUN="true")
        self.assert_ok(proc)
        spec = self._dep()["spec"]["template"]["spec"]
        volume = [v for v in spec["volumes"] if v["name"] == "db-ca"][0]
        self.assertEqual(volume["configMap"]["name"], "db-ca-bundle")
        self.assertFalse(volume["configMap"]["optional"])
        mount = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "db-ca"][0]
        self.assertEqual(mount["mountPath"], "/etc/db-ca")
        self.assertTrue(mount["readOnly"])

    def test_custom_mount_dir_is_honoured_and_reserved_paths_rejected(self):
        self.stage(enabled_config())
        self.assert_ok(self.run_deploy(DAILY_TLS_CA_CONFIGMAP="db-ca-bundle",
                                       DAILY_TLS_CA_MOUNT_DIR="/etc/pki/db", DAILY_DRY_RUN="true"))
        mount = [m for m in self._dep()["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
                 if m["name"] == "db-ca"][0]
        self.assertEqual(mount["mountPath"], "/etc/pki/db")

        for bad in ("/state/ca", "/config", "relative/path"):
            with self.subTest(bad):
                self.setUp()
                self.stage(enabled_config())
                proc = self.run_deploy(DAILY_TLS_CA_CONFIGMAP="db-ca-bundle",
                                       DAILY_TLS_CA_MOUNT_DIR=bad)
                self.assert_failed(proc, "DAILY_TLS_CA_MOUNT_DIR")

    def test_config_configmap_name_cannot_be_reused(self):
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_TLS_CA_CONFIGMAP="ai-daily-config")
        self.assert_failed(proc, "ai-daily-config")

    def test_missing_ca_configmap_on_cluster_stops_before_apply(self):
        self.stage(enabled_config())
        proc = self.run_deploy(DAILY_TLS_CA_CONFIGMAP="db-ca-bundle", KUBECTL_NO_CA_CM="1")
        self.assert_failed(proc, "CA ConfigMap db-ca-bundle 가 네임스페이스")
        self.assertFalse(self.marker.exists())


class PackagingTest(unittest.TestCase):
    """The image must ship every runtime asset the daily service imports or reads."""

    DOCKERFILE = AGENT_DIR / "daily" / "Dockerfile"

    def setUp(self):
        self.text = self.DOCKERFILE.read_text(encoding="utf-8")

    def _copied(self):
        # Join backslash continuations first: the module COPY spans three lines.
        joined = self.text.replace("\\\n", " ")
        copied = set()
        for line in joined.splitlines():
            stripped = line.strip()
            if not stripped.upper().startswith("COPY "):
                continue
            tokens = [t for t in stripped.split()[1:] if not t.startswith("--")]
            for token in tokens[:-1]:
                copied.add(token.rstrip("/"))
        return copied

    def test_every_daily_module_and_asset_is_copied(self):
        copied = self._copied()
        daily_dir = AGENT_DIR / "daily"
        missing = []
        for path in sorted(daily_dir.rglob("*")):
            if path.is_dir() or "__pycache__" in path.parts:
                continue
            if path.suffix not in (".py", ".sql", ".allowlist", ".json.sample"):
                continue
            rel = path.relative_to(daily_dir.parent).as_posix()
            parent = path.parent.relative_to(daily_dir.parent).as_posix()
            if rel not in copied and parent not in copied:
                missing.append(rel)
        self.assertEqual(missing, [], f"not COPYed into the image: {missing}")

    def test_query_assets_exist_and_are_packaged(self):
        queries = AGENT_DIR / "daily" / "queries"
        self.assertTrue(queries.is_dir(), "daily/queries missing")
        sql = sorted(p.name for p in queries.glob("*.sql"))
        self.assertTrue(sql, "no *.sql query assets found")
        self.assertIn("daily/queries", self._copied())

    def test_entrypoint_is_the_service_module(self):
        self.assertIn("daily.service", self.text)
        self.assertIn("/config", self.text)

    def test_requirements_are_pinned_with_lower_bounds(self):
        req = (AGENT_DIR / "daily" / "requirements.txt").read_text(encoding="utf-8")
        pkgs = [l.split("#")[0].strip() for l in req.splitlines()
                if l.strip() and not l.strip().startswith("#")]
        pkgs = [p for p in pkgs if p]
        self.assertTrue(pkgs)
        for pkg in pkgs:
            self.assertRegex(pkg, r"[><=]=", f"unpinned requirement: {pkg}")
        self.assertIn("tzdata", req)


@unittest.skipUnless((AGENT_DIR / "daily" / "service.py").is_file()
                     and (AGENT_DIR / "daily" / "config.py").is_file(),
                     "real daily service modules not present yet")
@unittest.skipIf(BASH is None, "bash not available")
class RealValidateContractTest(DailyDeployBase):
    """Runs against the real daily.service once the core modules land."""

    def test_real_validate_emits_the_agreed_contract_offline(self):
        self.stage(enabled_config(), cloud_tools=False, real_daily=True)
        proc = _run_argv(
            [PY, "-m", "daily.service", "--config",
             (self.agent / "config").as_posix(), "--validate"],
            cwd=self.agent.as_posix(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300,
            env={**os.environ, "PYTHONPATH": self.agent.as_posix(),
                 "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        for key in ("valid", "enabled", "targets", "run_at", "timezone", "servers",
                    "snapshot_bucket", "snapshot_prefix", "snapshot_kms_key_arn",
                    "report_topic_arn", "engines", "valkey_sources"):
            self.assertIn(key, data)
        self.assertTrue(data["valid"])
        self.assertTrue(data["enabled"])
        self.assertEqual(data["snapshot_bucket"], BUCKET)
        self.assertEqual(data["engines"], ["mysql"])

    def test_committed_default_config_is_off(self):
        committed = AGENT_DIR / "config" / "ai-daily.yaml"
        if not committed.is_file():
            self.skipTest("committed ai-daily.yaml not present yet")
        cfg = yaml.safe_load(committed.read_text(encoding="utf-8"))
        self.assertIs(cfg.get("enabled"), False, "committed default must stay OFF")


if __name__ == "__main__":
    unittest.main(verbosity=2)
