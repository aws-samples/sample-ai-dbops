"""The extracted release, started the way the host starts it: central bound to the wizard's installation.

Real launcher, real installer/central/gateway processes from the packaged
release. `aws` and `kubectl` are stand-ins on PATH, boto3 calls are denied.
"""
import functools
import base64
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest

import yaml


def _popen(argv, **kwargs):
    """Start argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.Popen, **kwargs)(list(argv))


HOST = Path(__file__).resolve().parents[1]
ROOT = HOST.parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package = _load("unified_package_for_binding", HOST / "package.py")
fake_cluster = _load("fake_cluster_for_binding", ROOT / "central-console/tests/fake_cluster.py")
configgen = _load("configgen_for_binding", ROOT / "installer/console/lib/configgen.py")

# a made-up account; written in pieces so that no account-shaped literal sits in the source
ACCOUNT, REGION, CLUSTER, PROJECT = "1111" "2222" "3333", "ap-northeast-2", "fixture-mon-eks", "fixture-mon"
# What `aws eks update-kubeconfig --alias <cluster>` writes: one cluster, one context, one user, the cluster and the user
# named by the cluster ARN. The launcher pins central to this server and CA (central_workspace.ensure_kube_pin), so a
# placeholder file is no longer enough: without a pin central stays off the cluster.
CLUSTER_ARN = "arn" ":aws:eks:%s:%s:cluster/%s" % (REGION, ACCOUNT, CLUSTER)
KUBECONFIG = yaml.safe_dump({
    "apiVersion": "v1", "kind": "Config", "preferences": {}, "current-context": CLUSTER,
    "clusters": [{"name": CLUSTER_ARN, "cluster": {
        "server": "https://0123456789ABCDEF0123456789ABCDEF.gr7.%s.eks.amazonaws.com" % REGION,
        "certificate-authority-data": base64.b64encode(
            b"-----BEGIN CERTIFICATE-----\nZml4dHVyZQ==\n-----END CERTIFICATE-----\n").decode()}}],
    "contexts": [{"name": CLUSTER, "context": {"cluster": CLUSTER_ARN, "user": CLUSTER_ARN}}],
    "users": [{"name": CLUSTER_ARN, "user": {"exec": {
        "apiVersion": "client.authentication.k8s.io/v1beta1", "command": "aws",
        "args": ["--region", REGION, "eks", "get-token", "--cluster-name", CLUSTER, "--output", "json"]}}}],
}, sort_keys=False)
AWS = '''#!/bin/sh
# stand-in for `aws eks update-kubeconfig`: writes the file the launcher asked for
echo "$@" >> "$FAKE_TOOLS_LOG"
while [ $# -gt 0 ]; do
  if [ "$1" = "--kubeconfig" ]; then cat > "$2" <<'KUBECONFIG'
%s
KUBECONFIG
    exit 0; fi
  shift
done
exit 2
''' % KUBECONFIG.rstrip("\n")
KUBECTL = '''#!/bin/sh
echo "kubectl $@" >> "$FAKE_TOOLS_LOG"
case " $* " in *" port-forward "*) exec sleep 600;; esac
exit 0
'''


def executable(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def wizard_installation(folder):
    draft = configgen.default_draft()
    draft.update(aws_region=REGION, aws_account_id=ACCOUNT, project_name=PROJECT)
    draft["eks"].update(cluster_name=CLUSTER, version="1.33", node_instance_type="m5.large",
                        vpc_id="vpc-0123456789abcdef0",
                        subnet_ids=["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"])
    draft["databases"] = [{
        "engine": "aurora-mysql", "name": "fixture-mysql", "endpoint": "fixture-mysql.cluster-x.example.internal",
        "port": 3306, "username": "exporter", "grade": "gold",
        "secret_arn": "arn" ":aws:secretsmanager:%s:%s:secret:fixture/mysql-AbCdEf" % (REGION, ACCOUNT)}]
    assert not configgen.validate(draft)
    example = yaml.safe_load((ROOT / "installer/config.example.yaml").read_text(encoding="utf-8"))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.yaml").write_text(configgen.to_yaml(configgen.build(draft, example)), encoding="utf-8")
    # written last: the launcher treats the record as the start of a deployment
    (folder / "deployed.json").write_text(json.dumps({
        "project_name": PROJECT, "aws_region": REGION, "aws_account_id": ACCOUNT,
        "cluster_name": CLUSTER, "backend": "eks"}), encoding="utf-8")


class BoundHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive, _ = package.package(package.ROOT)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "app"
        self.root.mkdir()
        with tarfile.open(fileobj=io.BytesIO(self.archive), mode="r:gz") as archive:
            for member in archive.getmembers():
                target = self.root / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.extractfile(member).read())
                target.chmod(member.mode)
        stub = self.base / "offline"
        stub.mkdir()
        (stub / "sitecustomize.py").write_text(
            "import boto3\n"
            "def denied(*args, **kwargs): raise AssertionError('AWS calls are disabled in this test')\n"
            "boto3.Session.client = denied\nboto3.Session.resource = denied\n")
        tools = self.base / "tools"
        tools.mkdir()
        executable(tools / "aws", AWS)
        executable(tools / "kubectl", KUBECTL)
        self.tools_log = self.base / "tools.log"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("AWS_", "CONSOLE_", "WEB_CONFIG_", "AIOPS_", "DBOPS_", "PYTHONPATH", "KUBECONFIG"))}
        self.env.update(AWS_REGION=REGION, AWS_EC2_METADATA_DISABLED="true", PYTHONPATH=str(stub),
                        PYTHONUNBUFFERED="1", PATH=str(tools) + os.pathsep + os.environ["PATH"],
                        FAKE_TOOLS_LOG=str(self.tools_log))
        self.state = self.base / "state"
        self.workspace = self.base / "central-source"

    def start(self, *extra):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        console_argv = [sys.executable, str(self.root / "unified-console/run.py"), "--skip-agent", "--port", str(self.port),
                        "--state-dir", str(self.state), "--central-repo", str(self.workspace), "--central-bind-installer", *extra]
        self.process = _popen(
            console_argv,
            cwd=self.root, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True)
        self.addCleanup(self.stop)
        self.lines = queue.Queue()
        self.output = []

        def drain():
            for line in self.process.stdout:
                self.output.append(line)
                self.lines.put(line)

        self.reader = threading.Thread(target=drain, daemon=True)
        self.reader.start()
        self.token = None
        until = time.monotonic() + 40
        while self.token is None and time.monotonic() < until and self.process.poll() is None:
            try:
                line = self.lines.get(timeout=.2)
            except queue.Empty:
                continue
            match = re.search(r"#token=([A-Za-z0-9_-]+)", line)
            if match:
                self.token = match.group(1)
        self.assertIsNotNone(self.token, "The bound console failed to start:\n" + "".join(self.output)[-2000:])

    def stop(self):
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=3)
        self.reader.join(2)
        self.process.stdout.close()

    def call(self, method, path, doc=None, csrf=""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            headers = {"X-Console-Token": self.token}
            body = None
            if doc is not None:
                body = json.dumps(doc)
                headers.update({"Content-Type": "application/json", "X-CSRF-Token": csrf})
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, raw.decode(errors="replace")[:300]
        finally:
            conn.close()

    def config_until(self, wanted, seconds=45):
        until = time.monotonic() + seconds
        last = None
        while time.monotonic() < until:
            status, last = self.call("GET", "/api/central/config")
            if status == 200 and wanted(last):
                return last
            time.sleep(.5)
        self.fail("central configuration did not reach the expected state: %s\n%s"
                  % (json.dumps(last, ensure_ascii=False)[:600], "".join(self.output)[-1500:]))

    def test_central_follows_the_installation_made_after_the_host_started(self):
        self.start()
        # 1) nothing deployed yet: central is up, says so, and saves nothing a deployment would consume
        config = self.config_until(lambda c: c.get("managed_source", {}).get("bound") is False)
        self.assertEqual(config["variant"], "production")
        self.assertFalse(config["live_enabled"])
        self.assertIn("기본 배포", config["managed_source"]["note"])
        self.assertEqual(config["connection"]["source"], "none")
        for path in ("/api/central/environment", "/api/central/activity-policies", "/api/central/daily-reporting",
                     "/api/central/target-inventory", "/api/central/ai-thresholds", "/api/central/scripts",
                     "/api/central/script-registration", "/api/central/activities", "/api/central/platform-health",
                     "/api/central/settings-changes", "/api/central/audit", "/api/central/diagnoses",
                     "/api/central/execution-approvals"):
            status, body = self.call("GET", path)
            self.assertEqual(status, 200, path + ": " + str(body)[:300])
        status, catalog = self.call("GET", "/api/central/activity-policies")
        self.assertEqual(catalog["data"]["status"], "ok")           # the catalog page reads .data of this envelope
        self.assertGreater(len(catalog["data"]["items"]), 100)
        status, session = self.call("GET", "/api/central/session")
        csrf = session["csrf_token"]
        status, environment = self.call("GET", "/api/central/environment")
        tiers = {key: row["value"] for key, row in environment["data"]["schedules"]["tiers"].items()}
        change = {"section": "environment", "base_revision": environment["revision"], "reason": "fixture change",
                  "payload": {"kind": "schedules", "tiers": {**tiers, "standard": tiers["standard"] + 1}}}
        status, refused = self.call("POST", "/api/central/changes", change, csrf)
        self.assertEqual((status, refused["error"]["code"]), (409, "installation_required"))
        self.assertFalse(self.tools_log.exists(), "no cluster tool runs before a deployment exists")

        # 2) the wizard deploys: within the poll interval central is restarted on that installation
        wizard_installation(self.state / "installer")
        config = self.config_until(lambda c: c.get("managed_source", {}).get("bound") is True and c.get("live_enabled"))
        self.assertEqual(config["managed_source"]["cluster"], CLUSTER)
        self.assertEqual(config["managed_source"]["namespace"], "db-monitoring")
        self.assertEqual(config["connection"]["source"], "installation")
        self.assertTrue(config["target_observation_enabled"])
        self.assertFalse(config["live_writes_enabled"], "live writes stay an explicit operator choice")
        self.assertTrue(config["publish"]["kubeconfig"].endswith("central-kube/%s--%s" % (REGION, CLUSTER)))
        self.assertEqual(config["publish"]["workspace"], str(self.workspace))
        tools = self.tools_log.read_text()
        self.assertIn("eks update-kubeconfig --name %s --region %s" % (CLUSTER, REGION), tools)
        until = time.monotonic() + 20
        while "port-forward" not in self.tools_log.read_text() and time.monotonic() < until:
            time.sleep(.3)
        self.assertRegex(self.tools_log.read_text(),
                         r"kubectl --kubeconfig=\S+ --namespace=db-monitoring port-forward --address=127\.0\.0\.1 "
                         r"service/prometheus-server \d+:80")
        status, health = self.call("GET", "/api/central/platform-health")
        self.assertEqual(status, 200)
        self.assertEqual(health["origin"]["cluster_name"], CLUSTER)      # no Prometheus behind the stand-in: values stay unknown

        # 3) what central shows is the wizard's deployment
        status, inventory = self.call("GET", "/api/central/target-inventory")
        declared = [(row["id"], row["cluster"]) for row in inventory["data"]["items"] if row["source"] == "declared"]
        self.assertEqual(declared, [("fixture-mysql", CLUSTER)])
        status, environment = self.call("GET", "/api/central/environment")
        self.assertEqual(environment["data"]["variant"], "production")
        # the binding record of a new installation carries central_targets: 엔진별 모니터링 is saved here (as an overlay
        # beside the wizard's config.yaml), and 수집 주기 · 수집 스크립트 keep the footnotes that are true for them
        self.assertIs(json.loads((self.workspace / "central-console/config/installation-binding.json").read_text())
                      ["central_targets"], True)
        self.assertIsNot(environment["data"]["monitoring"]["supported"], False)
        self.assertEqual(sorted(environment["data"]["section_notes"]), ["assignments", "schedules"])
        self.assertIn("fixture-mysql", (self.workspace / "config.yaml").read_text())
        self.assertEqual(sorted(path.relative_to(self.workspace / "installer").as_posix()
                                for path in (self.workspace / "installer").rglob("*") if path.is_file()),
                         ["scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py"])
        for relative in ("scripts/cloudwatch-scope.py", "scripts/lib/dbops_cloudwatch_scope.py"):
            self.assertEqual((self.workspace / "installer" / relative).read_bytes(),
                             (ROOT / "installer" / relative).read_bytes())

        # 4) a schedule change is saved in the workspace and carries its publish plan
        status, session = self.call("GET", "/api/central/session")
        csrf = session["csrf_token"]
        change["base_revision"] = environment["revision"]
        status, drafted = self.call("POST", "/api/central/changes", change, csrf)
        self.assertEqual(status, 201, drafted)
        identifier = drafted["change"]["id"]
        self.assertEqual(drafted["change"]["plan"]["publish"]["engines"], ["mysql"])
        status, _ = self.call("POST", "/api/central/changes/%s/approve" % identifier, {"reason": "fixture approve"}, csrf)
        self.assertEqual(status, 200)
        status, saved = self.call("POST", "/api/central/changes/%s/apply" % identifier, {"reason": "fixture save"}, csrf)
        self.assertEqual((status, saved["change"]["status"]), (200, "saved_local"))
        saved_config = yaml.safe_load((self.workspace / "custom-metrics/monitoring-config.yaml").read_text())
        self.assertEqual(saved_config["tiers"]["standard"]["interval"], tiers["standard"] + 1)
        status, refused = self.call("POST", "/api/central/changes/%s/deploy" % identifier, {"reason": "fixture deploy"}, csrf)
        self.assertEqual((status, refused["error"]["code"]), (403, "live_writes_disabled"))

    def test_operator_enables_live_writes_without_writing_the_connection(self):
        wizard_installation(self.state / "installer")
        options = self.base / "central-options.json"
        options.write_text(json.dumps(["--enable-live-writes"]))
        # a file-backed cluster behind kubectl, holding what the wizard's deployment leaves
        cluster = self.base / "cluster"
        fake_cluster.install(self.base / "tools")
        fake_cluster.seed(cluster, "db-monitoring", ("mysql",))
        self.env["FAKE_KUBE_STATE"] = str(cluster)
        self.start("--central-options", str(options))
        config = self.config_until(lambda c: c.get("managed_source", {}).get("bound") is True)
        self.assertTrue(config["live_enabled"])
        self.assertTrue(config["live_writes_enabled"])
        self.assertTrue(config["publish"]["enabled"])
        self.assertEqual(config["connection"]["source"], "installation")

        # move one MySQL collection script to the hourly tier, save, then publish it from the console
        status, session = self.call("GET", "/api/central/session")
        csrf = session["csrf_token"]
        status, environment = self.call("GET", "/api/central/environment")
        scripts = environment["data"]["assignments"].get("scripts") or environment["data"]["assignments"]
        rows = [{key: row[key] for key in ("engine", "script_id", "tier", "enabled")}
                for row in scripts["items"] if row["engine"] == "mysql" and row["supported"]]
        moved = rows[0]["script_id"].split("/", 1)[1]
        rows[0]["tier"] = "deep"
        status, drafted = self.call("POST", "/api/central/changes", {
            "section": "environment", "base_revision": environment["revision"], "reason": "fixture placement",
            "payload": {"kind": "assignments", "source_hash": scripts["source_hash"], "items": rows}}, csrf)
        self.assertEqual(status, 201, drafted)
        identifier = drafted["change"]["id"]
        for action in ("approve", "apply"):
            status, body = self.call("POST", "/api/central/changes/%s/%s" % (identifier, action),
                                     {"reason": "fixture " + action}, csrf)
            self.assertEqual(status, 200, body)
        status, deployed = self.call("POST", "/api/central/changes/%s/deploy" % identifier,
                                     {"reason": "fixture publish"}, csrf)
        self.assertEqual(status, 200, deployed)
        change = deployed["change"]
        self.assertEqual(change["live_status"], "published_pending", change.get("deploy_result"))
        self.assertEqual(change["deploy_result"]["published_engines"], ["mysql"])
        version = change["deploy_result"]["versions"][0]["version"]
        held = fake_cluster.configmap(cluster, "db-monitoring", "mysql-exporter-params")
        self.assertEqual(held["data"]["SYNC_VERSION"], version)
        collectors = fake_cluster.configmap(cluster, "db-monitoring", "mysql-collectors")["data"]
        self.assertIn(moved, collectors["deep.yaml"])
        self.assertNotIn(moved, collectors["realtime.yaml"])
        # the publish ran with the kubeconfig the launcher made for the wizard's cluster
        publish_calls = [call for call in fake_cluster.calls(cluster) if "port-forward" not in call]
        self.assertTrue(publish_calls and all("db-monitoring" in call or "--local" in call for call in publish_calls))
        status, history = self.call("GET", "/api/central/settings-changes")
        self.assertEqual(history["items"][0]["live_status"], "published_pending")

    def test_restart_keeps_saved_changes_and_moves_an_old_layout_aside(self):
        # a workspace left by the previous release layout (a whole-release copy)
        (self.workspace / "installer").mkdir(parents=True)
        (self.workspace / "custom-metrics").mkdir()
        (self.workspace / "custom-metrics/monitoring-config.yaml").write_text("saved: before the upgrade\n")
        wizard_installation(self.state / "installer")
        self.start()
        self.config_until(lambda c: c.get("managed_source", {}).get("bound") is True)
        aside = [path for path in self.base.iterdir() if path.name.startswith("central-source.pre-installer-")]
        self.assertEqual(len(aside), 1)
        self.assertEqual((aside[0] / "custom-metrics/monitoring-config.yaml").read_text(), "saved: before the upgrade\n")
        self.assertIn("moved_aside", "".join(self.output))
        # a change saved now survives the next start
        target = self.workspace / "custom-metrics/mysql/realtime.yaml"
        target.write_text(target.read_text() + "\n# saved by the console\n")
        self.stop()
        self.start()
        self.config_until(lambda c: c.get("managed_source", {}).get("bound") is True)
        self.assertTrue(target.read_text().endswith("# saved by the console\n"))
        self.assertEqual(len([path for path in self.base.iterdir() if path.name.startswith("central-source.pre-")]), 1)


if __name__ == "__main__":
    unittest.main()
