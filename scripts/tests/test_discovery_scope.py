# -*- coding: utf-8 -*-
"""Offline tests for the WS discovery scope (scripts/lib/dbops_discovery_scope.py + db-discovery.sh).

The bash part runs the real scripts/db-discovery.sh (--once / --validate) against fake
aws/kubectl/jq executables on PATH. No AWS, Kubernetes or DB access happens.
Set DBOPS_TEST_BASH to a bash >= 4 (Git bash on Windows); otherwise the bash tests skip.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LIB = REPO / "scripts" / "lib" / "dbops_discovery_scope.py"
SCRIPT = REPO / "scripts" / "db-discovery.sh"

HUB = "111111111111"
ACCT = "222222222222"
REGION = "ap-northeast-2"
OTHER_REGION = "us-east-1"
ROLE = "arn:aws:iam::%s:role/dbops-discovery-target" % ACCT


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def _load_lib():
    spec = importlib.util.spec_from_file_location("dbops_discovery_scope_under_test", LIB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


scope = _load_lib()


def _doc(**over):
    doc = scope.default()
    doc.update(over)
    return doc


class ScopeLibTest(unittest.TestCase):
    def test_repo_default_file_is_legacy_default(self):
        self.assertEqual(scope.load(REPO), scope.default())
        env = dict(scope.render_env(scope.load(REPO), HUB, REGION))
        self.assertEqual(env["DISCOVERY_TARGETS"], "")
        self.assertEqual(env["DISCOVERY_EXCLUDED_IDENTIFIERS"], "")
        self.assertEqual(env["DISCOVERY_ENABLED_ENGINES"], "mysql,postgresql,sqlserver,redis")

    def test_unsupported_engines_rejected_with_reason(self):
        for engine in ("oracle", "dynamodb"):
            with self.assertRaises(scope.ScopeError) as ctx:
                scope.validate(_doc(engines=["mysql", engine]))
            self.assertIn(scope.UNSUPPORTED_ENGINES[engine], str(ctx.exception))
        with self.assertRaises(scope.ScopeError):
            scope.validate(_doc(engines=[]))

    def test_excluded_identifier_forms(self):
        ok = scope.validate(_doc(excluded_identifiers=["orders", "%s:%s:orders" % (ACCT, OTHER_REGION)]))
        self.assertEqual(len(ok["excluded_identifiers"]), 2)
        for bad in ("1:ap-northeast-2:orders", "%s:orders" % ACCT, "-bad", "a;b", "orders,x"):
            with self.assertRaises(scope.ScopeError, msg=bad):
                scope.validate(_doc(excluded_identifiers=[bad]))

    def test_cross_account_role_must_belong_to_target_account(self):
        foreign = "arn:aws:iam::%s:role/x" % HUB
        with self.assertRaises(scope.ScopeError):
            scope.validate(_doc(accounts=[{"account_id": ACCT, "role_arn": foreign, "regions": [REGION]}]), HUB)
        with self.assertRaises(scope.ScopeError):
            scope.validate(_doc(accounts=[{"account_id": ACCT, "role_arn": "", "regions": [REGION]}]), HUB)
        with self.assertRaises(scope.ScopeError):
            scope.validate(_doc(accounts=[{"account_id": ACCT, "role_arn": "arn:aws:iam::%s:user/x" % ACCT,
                                           "regions": [REGION]}]), HUB)
        hub_ok = scope.validate(_doc(accounts=[{"account_id": HUB, "role_arn": "", "regions": [REGION]}]), HUB)
        self.assertEqual(hub_ok["accounts"][0]["role_arn"], "")

    def test_duplicate_account_and_bad_region_rejected(self):
        row = {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION]}
        with self.assertRaises(scope.ScopeError):
            scope.validate(_doc(accounts=[row, dict(row)]), HUB)
        with self.assertRaises(scope.ScopeError):
            scope.validate(_doc(accounts=[dict(row, regions=["Seoul"])]), HUB)
        with self.assertRaises(scope.ScopeError):
            scope.validate(_doc(accounts=[dict(row, regions=[])]), HUB)

    def test_same_name_targets_get_distinct_stable_suffixes(self):
        doc = _doc(accounts=[
            {"account_id": HUB, "role_arn": "", "regions": [REGION]},
            {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION, OTHER_REGION]},
        ])
        rows = scope.targets(scope.validate(doc, HUB), HUB, REGION)
        suffixes = [r[3] for r in rows]
        self.assertEqual(suffixes[0], "")
        self.assertEqual(len(set(suffixes)), 3)
        self.assertEqual(suffixes[1], scope.target_suffix(ACCT, REGION))
        self.assertEqual(scope.target_suffix(ACCT, REGION), scope.target_suffix(ACCT, REGION))
        hub_other = scope.targets(scope.validate(_doc(accounts=[
            {"account_id": HUB, "role_arn": "", "regions": [OTHER_REGION]}]), HUB), HUB, REGION)
        self.assertNotEqual(hub_other[0][3], "")

    def test_assume_role_policy_only_configured_roles(self):
        self.assertIsNone(scope.assume_role_policy(scope.default()))
        policy = scope.assume_role_policy(_doc(accounts=[
            {"account_id": HUB, "role_arn": "", "regions": [REGION]},
            {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION]},
        ]))
        stmt = policy["Statement"][0]
        self.assertEqual(stmt["Action"], "sts:AssumeRole")
        self.assertEqual(stmt["Resource"], [ROLE])

    def test_cli_validate_and_render(self):
        tmp = Path(tempfile.mkdtemp(prefix="wsscope-cli-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "auto-discovery").mkdir()
        (tmp / scope.SCOPE_REL).write_text(json.dumps(_doc(accounts=[
            {"account_id": ACCT, "role_arn": "arn:aws:iam::%s:role/x" % HUB, "regions": [REGION]}])),
            encoding="utf-8")
        bad = _run_argv([sys.executable, str(LIB), "validate", "--repo", str(tmp), "--hub-account", HUB],
                             capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        out = _run_argv([sys.executable, str(LIB), "render-env", "--repo", str(REPO),
                              "--hub-account", HUB, "--hub-region", REGION], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(all(line.startswith("DISCOVERY_") for line in out.stdout.splitlines()))


def _find_bash():
    cands = [os.environ.get("DBOPS_TEST_BASH", ""),
             r"C:\Program Files\Git\bin\bash.exe",
             os.path.expanduser(r"~\AppData\Local\Programs\Git\bin\bash.exe")]
    if os.name != "nt":
        cands.append(shutil.which("bash") or "")
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


BASH = _find_bash()

FAKE_AWS = r'''
import json, os, sys
args = sys.argv[1:]
world = json.load(open(os.environ["FAKE_WORLD"], encoding="utf-8"))
hub = os.environ["FAKE_HUB"]
key = os.environ.get("AWS_ACCESS_KEY_ID", "")
account = key[2:] if key.startswith("AK") else hub

def opt(name, default=""):
    return args[args.index(name) + 1] if name in args else default

region = opt("--region", os.environ.get("AWS_REGION", ""))
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"account": account, "region": region, "args": args}) + "\n")

def out(obj, text=False):
    data = obj if text else json.dumps(obj)
    sys.stdout.buffer.write((data + "\n").encode("utf-8"))
    sys.exit(0)

def fail(msg):
    sys.stderr.buffer.write((msg + "\n").encode("utf-8"))
    sys.exit(255)

if args[:2] == ["configure", "get"]:
    out("ap-northeast-2", True)
svc, op = args[0], args[1]
if svc == "sts" and op == "assume-role":
    arn = opt("--role-arn")
    if opt("--external-id") != "db-monitoring-cross-account" or arn in world.get("deny_roles", []):
        fail("An error occurred (AccessDenied) when calling the AssumeRole operation")
    target = arn.split(":")[4]
    out({"Credentials": {"AccessKeyId": "AK" + target, "SecretAccessKey": "s", "SessionToken": "t"}})
if svc == "sts" and op == "get-caller-identity":
    out(world.get("caller_override", {}).get(account, account), True)
if svc == "secretsmanager":
    out(json.dumps({"username": "monitor", "password": "pw"}), True)
db = world.get("accounts", {}).get(account, {}).get(region)
if db is None:
    fail("An error occurred (AccessDenied): no fake world for %s/%s" % (account, region))
if "--max-items" in args:
    out([])
if svc == "rds" and op == "describe-db-clusters":
    if "--db-cluster-identifier" in args:
        cid = opt("--db-cluster-identifier")
        for c in db.get("clusters", []):
            if c["id"] == cid:
                if "--output" in args and opt("--output") == "text":
                    out(next((i["id"] for i in c["instances"] if i.get("writer")), "None"), True)
                out({"DBClusters": [{"DBClusterIdentifier": cid}]})
        fail("An error occurred (DBClusterNotFoundFault) cluster %s not found" % cid)
    out([[c["id"], c["engine"], c["id"] + ".cluster", c["id"] + ".ro", c.get("status", "available")]
         for c in db.get("clusters", [])])
if svc == "rds" and op == "describe-db-instances":
    if "--db-instance-identifier" in args:
        iid = opt("--db-instance-identifier")
        known = [i["id"] for i in db.get("instances", [])] + [
            m["id"] for c in db.get("clusters", []) for m in c["instances"]]
        if iid in known:
            out({"DBInstances": [{"DBInstanceIdentifier": iid}]})
        fail("An error occurred (DBInstanceNotFound) %s not found" % iid)
    if "--filters" in args:
        cid = opt("--filters").split("Values=")[1]
        c = next(c for c in db["clusters"] if c["id"] == cid)
        out([[i["id"], i["id"] + "." + region + ".rds", 3306, i.get("status", "available")] for i in c["instances"]])
    out([[i["id"], i["engine"], i["id"] + "." + region + ".rds", i.get("port", 3306), i.get("status", "available")]
         for i in db.get("instances", [])])
if svc == "elasticache" and op == "describe-cache-clusters":
    if "--cache-cluster-id" in args:
        cid = opt("--cache-cluster-id")
        if cid in [c["id"] for c in db.get("cache", [])]:
            out([None, False, False])
        fail("An error occurred (CacheClusterNotFound) %s" % cid)
    out([[c["id"], c["engine"], c["id"] + ".cache", 6379, c.get("status", "available")] for c in db.get("cache", [])])
if svc == "elasticache" and op == "describe-replication-groups":
    fail("An error occurred (ReplicationGroupNotFoundFault) %s" % opt("--replication-group-id"))
fail("fake aws: unsupported call %r" % args)
'''

FAKE_JQ = r'''
import json, sys
args = sys.argv[1:]
flags = [a for a in args if a.startswith("-")]
expr = [a for a in args if not a.startswith("-")][0]
data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "null")
w = lambda s: sys.stdout.buffer.write((s + "\n").encode("utf-8"))
if expr == ".[] | @tsv":
    for row in data:
        w("\t".join("" if v is None else str(v) for v in row))
elif expr.startswith(".Credentials.") and expr.endswith("// empty"):
    v = (data or {}).get("Credentials", {}).get(expr.split(".")[2].split()[0])
    if v:
        w(v)
elif "-e" in flags and "username" in expr and "password" in expr:
    ok = all(isinstance(data.get(k), str) and data.get(k) for k in ("username", "password"))
    if not ok:
        sys.exit(1)
    w("true")
elif expr == ".password":
    w(str(data.get("password")))
elif expr.startswith(".username //"):
    w(data.get("username") or "monitor")
else:
    sys.stderr.write("fake jq: unsupported %r\n" % expr)
    sys.exit(3)
'''

FAKE_KUBECTL = r'''
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_KLOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")
if "-f" in args and "-" in args:
    sys.stdin.buffer.read()
if args[:2] == ["get", "deployments"]:
    for line in json.load(open(os.environ["FAKE_WORLD"], encoding="utf-8")).get("deployments", []):
        sys.stdout.buffer.write((line + "\n").encode("utf-8"))
sys.exit(0)
'''


@unittest.skipUnless(BASH, "bash(>=4) 없음 — DBOPS_TEST_BASH 로 지정")
class DiscoveryScriptStubTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wsscope-sh-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        py = Path(sys.executable).as_posix()
        for name, src in (("aws", FAKE_AWS), ("jq", FAKE_JQ), ("kubectl", FAKE_KUBECTL)):
            (self.tmp / ("fake_%s.py" % name)).write_text(src, encoding="utf-8")
            wrapper = bindir / name
            wrapper.write_bytes(('#!/bin/sh\nexec "%s" "%s" "$@"\n'
                                 % (py, (self.tmp / ("fake_%s.py" % name)).as_posix())).encode("ascii"))
            wrapper.chmod(0o755)
        self.bindir = bindir

    def run_script(self, world, doc=None, mode="--once", extra_env=None):
        world_path = self.tmp / "world.json"
        world_path.write_text(json.dumps(world), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "DISCOVERY_"))}
        env.update({
            "FAKE_WORLD": world_path.as_posix(), "FAKE_LOG": (self.tmp / "aws.log").as_posix(),
            "FAKE_KLOG": (self.tmp / "kubectl.log").as_posix(), "FAKE_HUB": HUB,
            "AWS_REGION": REGION, "WORKSHOP_NAME": "ws", "NAMESPACE": "observability",
            "MSYS_NO_PATHCONV": "1", "MSYS2_ARG_CONV_EXCL": "*",
        })
        if doc is not None:
            env.update(dict(scope.render_env(doc, HUB, REGION)))
        env.update(extra_env or {})
        for log in ("aws.log", "kubectl.log"):
            (self.tmp / log).write_text("", encoding="utf-8")
        cmd = 'export PATH="%s:$PATH"; exec bash "%s" %s' % (
            self._bash_path(self.bindir), self._bash_path(SCRIPT), mode)
        proc = _run_argv([BASH, "-c", cmd], env=env, capture_output=True, timeout=180)
        self.output = proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
        self.aws = [json.loads(l) for l in (self.tmp / "aws.log").read_text(encoding="utf-8").splitlines() if l]
        self.kube = [json.loads(l) for l in (self.tmp / "kubectl.log").read_text(encoding="utf-8").splitlines() if l]
        return proc.returncode

    @staticmethod
    def _bash_path(p):
        p = Path(p).resolve().as_posix()
        if os.name == "nt" and len(p) > 1 and p[1] == ":":
            return "/" + p[0].lower() + p[2:]
        return p

    def exporters(self):
        return sorted({a[2] for a in self.kube if a[:2] == ["get", "deployment"] and len(a) > 2})

    def db_instance_labels(self):
        return sorted(x.split("=", 1)[1] for a in self.kube if a[:1] == ["label"]
                      for x in a if x.startswith("db_instance="))

    def deletes(self):
        return sorted(a[-2].split("db_instance=")[1] for a in self.kube
                      if a[:2] == ["delete", "deployment"])

    @staticmethod
    def world_one(name="orders", engine="mysql"):
        return {"instances": [{"id": name, "engine": engine}]}

    def test_legacy_without_scope_env(self):
        rc = self.run_script({"accounts": {HUB: {REGION: self.world_one()}}})
        self.assertEqual(rc, 0, self.output)
        self.assertEqual(self.exporters(), ["mysql-exporter-orders"])
        self.assertFalse([c for c in self.aws if c["args"][:2] == ["sts", "assume-role"]])

    def test_same_name_db_isolated_per_account_and_region(self):
        doc = _doc(accounts=[
            {"account_id": HUB, "role_arn": "", "regions": [REGION]},
            {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION, OTHER_REGION]},
        ])
        world = {"accounts": {HUB: {REGION: self.world_one()},
                              ACCT: {REGION: self.world_one(), OTHER_REGION: self.world_one()}}}
        rc = self.run_script(world, doc)
        self.assertEqual(rc, 0, self.output)
        s1, s2 = scope.target_suffix(ACCT, REGION), scope.target_suffix(ACCT, OTHER_REGION)
        self.assertEqual(self.exporters(), sorted(["mysql-exporter-orders", "mysql-exporter-orders" + s1,
                                                   "mysql-exporter-orders" + s2]))
        self.assertEqual(self.db_instance_labels(), sorted(["orders", "orders" + s1, "orders" + s2]))
        secrets = sorted((c["account"], c["region"], c["args"][c["args"].index("--secret-id") + 1])
                         for c in self.aws if c["args"][:1] == ["secretsmanager"])
        self.assertEqual(secrets, sorted([(HUB, REGION, "/db-monitoring/orders/credentials"),
                                          (ACCT, REGION, "/db-monitoring/orders/credentials"),
                                          (ACCT, OTHER_REGION, "/db-monitoring/orders/credentials")]))
        assumed = [c for c in self.aws if c["args"][:2] == ["sts", "assume-role"]]
        self.assertEqual(len(assumed), 2)
        self.assertTrue(all("--external-id" in c["args"] for c in assumed))

    def test_engine_filter_and_exclusion_skip_new_discovery_only(self):
        doc = _doc(engines=["mysql"],
                   excluded_identifiers=["legacy-db", "%s:%s:orders" % (ACCT, OTHER_REGION)],
                   accounts=[{"account_id": HUB, "role_arn": "", "regions": [REGION]},
                             {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION, OTHER_REGION]}])
        hub_world = {"instances": [{"id": "orders", "engine": "mysql"}, {"id": "billing", "engine": "postgres"},
                                   {"id": "legacy-db", "engine": "mysql"}],
                     "clusters": [{"id": "aur-pg", "engine": "aurora-postgresql",
                                   "instances": [{"id": "aur-pg-1", "writer": True}]}],
                     "cache": [{"id": "ws-cache", "engine": "redis"}]}
        world = {"accounts": {HUB: {REGION: hub_world},
                              ACCT: {REGION: self.world_one(), OTHER_REGION: self.world_one()}},
                 "deployments": ["redis-exporter\tws-cache"]}
        rc = self.run_script(world, doc, extra_env={"AUTO_CLEANUP": "true"})
        self.assertEqual(rc, 0, self.output)
        s1 = scope.target_suffix(ACCT, REGION)
        self.assertEqual(self.exporters(), sorted(["mysql-exporter-orders", "mysql-exporter-orders" + s1]))
        self.assertIn("모니터링 제외(scope)", self.output)
        self.assertEqual(self.deletes(), [], "엔진 제외/제외 목록은 기존 Exporter 를 삭제하지 않는다")

    def test_aurora_cluster_exclusion_skips_members(self):
        doc = _doc(excluded_identifiers=["aur-my"])
        world = {"accounts": {HUB: {REGION: {"clusters": [
            {"id": "aur-my", "engine": "aurora-mysql", "instances": [{"id": "aur-my-1", "writer": True}]},
            {"id": "aur-ok", "engine": "aurora-mysql", "instances": [{"id": "aur-ok-1", "writer": True}]}]}}}}
        rc = self.run_script(world, doc)
        self.assertEqual(rc, 0, self.output)
        self.assertEqual(self.exporters(), ["mysql-exporter-aur-ok-1"])

    def test_cleanup_touches_only_current_target_and_probes_real_id(self):
        doc = _doc(accounts=[{"account_id": HUB, "role_arn": "", "regions": [REGION]},
                             {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION, OTHER_REGION]}])
        s1, s2 = scope.target_suffix(ACCT, REGION), scope.target_suffix(ACCT, OTHER_REGION)
        world = {"accounts": {HUB: {REGION: self.world_one()},
                              ACCT: {REGION: self.world_one(), OTHER_REGION: {}}},
                 "deployments": ["mysql-exporter\torders", "mysql-exporter\tgone",
                                 "mysql-exporter\torders" + s1, "mysql-exporter\tgone" + s1,
                                 "mysql-exporter\torders" + s2]}
        rc = self.run_script(world, doc, extra_env={"AUTO_CLEANUP": "true"})
        self.assertEqual(rc, 0, self.output)
        self.assertEqual(self.deletes(), sorted(["gone", "gone" + s1, "orders" + s2]))
        probes = [(c["account"], c["region"], c["args"][c["args"].index("--db-instance-identifier") + 1])
                  for c in self.aws if "--db-instance-identifier" in c["args"]]
        self.assertTrue(all(not p[2].endswith((s1, s2)) for p in probes), probes)
        self.assertIn((ACCT, REGION, "gone"), probes)
        self.assertNotIn((HUB, REGION, "gone" + s1), probes)

    def test_failed_target_isolated_and_cleanup_skipped(self):
        doc = _doc(accounts=[{"account_id": HUB, "role_arn": "", "regions": [REGION]},
                             {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION, OTHER_REGION]}])
        s2 = scope.target_suffix(ACCT, OTHER_REGION)
        world = {"accounts": {HUB: {REGION: self.world_one()}, ACCT: {REGION: self.world_one()}},
                 "deployments": ["mysql-exporter\torders" + s2]}
        rc = self.run_script(world, doc, extra_env={"AUTO_CLEANUP": "true"})
        self.assertEqual(rc, 1, self.output)
        self.assertIn("mysql-exporter-orders", self.exporters())
        self.assertEqual(self.deletes(), [], "조회 실패 대상의 Exporter 는 보존")

    def test_caller_account_mismatch_stops_target(self):
        doc = _doc(accounts=[{"account_id": HUB, "role_arn": "", "regions": [REGION]},
                             {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION]}])
        world = {"accounts": {HUB: {REGION: self.world_one()}, ACCT: {REGION: self.world_one()}},
                 "caller_override": {ACCT: "333333333333"}}
        rc = self.run_script(world, doc)
        self.assertEqual(rc, 1, self.output)
        self.assertEqual(self.exporters(), ["mysql-exporter-orders"])
        self.assertFalse([c for c in self.aws if c["account"] == ACCT and c["args"][0] in ("rds", "elasticache")])

    def test_validate_mode_checks_each_target(self):
        doc = _doc(accounts=[{"account_id": HUB, "role_arn": "", "regions": [REGION]},
                             {"account_id": ACCT, "role_arn": ROLE, "regions": [REGION]}])
        world = {"accounts": {HUB: {REGION: {}}, ACCT: {REGION: {}}}}
        self.assertEqual(self.run_script(world, doc, mode="--validate"), 0, self.output)
        self.assertEqual(self.kube, [])
        world["deny_roles"] = [ROLE]
        self.assertEqual(self.run_script(world, doc, mode="--validate"), 1, self.output)
        self.assertEqual(self.kube, [])


if __name__ == "__main__":
    unittest.main()
