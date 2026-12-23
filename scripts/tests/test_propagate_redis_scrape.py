"""custom-metrics-propagate.sh(루트/installer) redis scrape annotation 시험 — bash + fake kubectl shim(네트워크·실제 kubectl 0).

fake kubectl 은 PATH 맨 앞의 sh shim 이며 지원하지 않는 명령은 rc 97 로 실패한다(실제 kubectl/aws 로 폴백하지 않음).
실행: PYTHONUTF8=1 python scripts/tests/test_propagate_redis_scrape.py   (bash 필요, 없으면 skip. BASH_EXE 로 지정 가능)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
PRODUCT = SCRIPTS.parent
ROOT_SH = PRODUCT / "custom-metrics" / "custom-metrics-propagate.sh"
INST_SH = PRODUCT / "installer" / "custom-metrics" / "custom-metrics-propagate.sh"
def _resolve_bash():
    """Locate the test shell: $BASH_EXE when set, else bash on PATH."""
    return os.environ.get("BASH_EXE") or shutil.which("bash")


def _run_command(argv, **kwargs):
    """Run a test command from a list-form argv (never a shell string) with subprocess.run's own semantics."""
    if not isinstance(argv, list):
        raise TypeError("argv must be a list")
    call = [argv]
    return subprocess.run(*call, **kwargs)


BASH = _resolve_bash()
BEGIN, END = "# >>> F1 redis-scrape", "# <<< F1 redis-scrape"


def fwd(p):
    return str(p).replace("\\", "/")


FAKE_KUBECTL = r'''
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": args}, ensure_ascii=False) + "\n")
sp = os.environ["FAKE_STATE"]
state = json.load(open(sp, encoding="utf-8"))
cms, deps = state["cms"], state["deps"]
ns = args[args.index("-n") + 1] if "-n" in args else "default"


def save():
    json.dump(state, open(sp, "w", encoding="utf-8"))


def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


def ev(obj, tok):
    path = tok[1:-1]
    if not path.startswith("."):
        sys.stderr.write("fake: unsupported jsonpath %r\n" % tok)
        sys.exit(98)
    cur = obj
    for p in re.split(r"(?<!\\)\.", path)[1:]:
        p = p.replace("\\.", ".")
        m = re.fullmatch(r"(.+?)\[(\d+)\]", p)
        key, idx = (m.group(1), int(m.group(2))) if m else (p, None)
        if not isinstance(cur, dict) or key not in cur:
            return ""
        cur = cur[key]
        if idx is not None:
            if not isinstance(cur, list) or idx >= len(cur):
                return ""
            cur = cur[idx]
    return cur if isinstance(cur, str) else json.dumps(cur, sort_keys=True)


def render(obj, jp):
    expr = jp[len("jsonpath="):]
    return "".join(ev(obj, t) if t.startswith("{") else t for t in re.split(r"(\{[^}]*\})", expr))


fail = os.environ.get("FAKE_FAIL")
if fail and args and args[0] == "get" and fail in " ".join(args):
    sys.stderr.write("fake: Unable to connect to the server\n")
    sys.exit(1)
cmd = args[0] if args else ""
jp = args[args.index("-o") + 1] if "-o" in args else ""
if cmd == "get" and args[1] == "deployments":
    if "-l" not in args:
        sys.exit(0)
    want = dict(kv.split("=", 1) for kv in args[args.index("-l") + 1].split(","))
    for name, d in sorted(deps.items()):
        if all(d["metadata"]["labels"].get(k) == v for k, v in want.items()):
            out(name + "\n")
    sys.exit(0)
if cmd == "get" and args[1] == "deployment":
    if args[2] not in deps:
        sys.stderr.write('Error from server (NotFound): deployments "%s" not found\n' % args[2])
        sys.exit(1)
    if "metadata.labels.managed-by" in jp:
        if os.environ.get("FAKE_FAIL_OWNERSHIP"):
            sys.stderr.write("fake: unable to query management labels\n")
            sys.exit(1)
        obj = deps[args[2]]
        out("%s;%s" % (obj["metadata"]["labels"].get("managed-by", ""),
                       obj["metadata"]["labels"].get("exporter-type", "")))
        sys.exit(0)
    out(render(deps[args[2]], jp))
    sys.exit(0)
if cmd == "get" and args[1] == "configmap":
    if args[2] not in cms:
        if "--ignore-not-found" in args:
            sys.exit(0)
        sys.stderr.write('Error from server (NotFound): configmaps "%s" not found\n' % args[2])
        sys.exit(1)
    if jp:
        out(render({"data": cms[args[2]]}, jp))
    else:
        out("%s\n" % args[2])
    sys.exit(0)
if cmd == "rollout" and args[1] == "status":
    sys.exit(1 if os.environ.get("FAKE_ROLLOUT_FAIL") else 0)
if cmd == "rollout" and args[1] in ("pause", "resume", "undo"):
    sys.exit(0)
if cmd == "set" and args[1] in ("image", "env"):
    sys.exit(0)
if cmd == "annotate" and args[1] == "deployment":
    ann = deps[args[2]]["metadata"].setdefault("annotations", {})
    for a in args[3:]:
        if "=" in a and not a.startswith("-"):
            k, _, v = a.partition("=")
            ann[k] = v
    save()
    sys.exit(0)
if cmd == "patch" and args[1] == "deployment":
    body = json.loads(args[args.index("-p") + 1])
    ann = body["spec"]["template"]["metadata"]["annotations"]
    tpl = deps[args[2]]["spec"]["template"]["metadata"].setdefault("annotations", {})
    for k, v in ann.items():
        if v is None:
            tpl.pop(k, None)
        else:
            tpl[k] = v
    save()
    sys.exit(0)
open(os.environ["FAKE_LOG"] + ".unsupported", "a", encoding="utf-8").write(json.dumps(args) + "\n")
sys.stderr.write("fake kubectl: unexpected command %r\n" % args)
sys.exit(97)
'''

CMS = {
    "redis": ["redis-exporter-params", "redis-exporter-env", "redis-custom-queries-realtime", "redis-custom-queries-standard",
              "redis-custom-queries-deep", "redis-custom-lua"],
    "mysql": ["mysql-exporter-params", "mysql-exporter-env", "mysql-custom-queries-realtime", "mysql-custom-queries-standard",
              "mysql-custom-queries-deep", "mysql-collectors"],
}
TPL = {"custom-metrics/checksum": "x", "custom-metrics/sync-version": "x"}


@unittest.skipUnless(BASH, "bash not available")
class _Harness(unittest.TestCase):
    SH = ROOT_SH

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._assert_supported)
        self.t = Path(self._tmp.name)
        (self.t / "bin").mkdir()
        (self.t / "bin" / "fake_kubectl.py").write_text(FAKE_KUBECTL, encoding="utf-8")
        p = self.t / "bin" / "kubectl"
        p.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (fwd(sys.executable), fwd(self.t / "bin" / "fake_kubectl.py")),
                     encoding="utf-8", newline="\n")
        p.chmod(0o755)
        self.state = self.t / "state.json"
        self.log = self.t / "calls.jsonl"
        self.log.write_text("", encoding="utf-8")
        self.state.write_text(json.dumps({"cms": {}, "deps": {}}), encoding="utf-8")
        text = self.SH.read_text(encoding="utf-8")
        cut = text.rindex('\nmain "$@"')
        self.lib = self.t / "propagate-lib.sh"
        self.lib.write_text(text[:cut] + "\n", encoding="utf-8", newline="\n")

    # ── 상태 ──
    def _st(self):
        return json.loads(self.state.read_text(encoding="utf-8"))

    def _put(self, st):
        self.state.write_text(json.dumps(st), encoding="utf-8")

    def seed(self, eng="redis", params=None, tpl=None, applied=None, labels=None, name=None):
        st = self._st()
        for cm in CMS[eng]:
            st["cms"][cm] = {}
        st["cms"][eng + "-exporter-params"] = dict(params or {"SYNC_VERSION": "v7", "IMAGE": "img:1"})
        meta = {"labels": labels or {"custom-metrics/engine": eng}, "annotations": {}}
        if applied:
            meta["annotations"]["custom-metrics/applied-checksum"] = applied
        st["deps"][name or eng + "-exporter-a"] = {
            "metadata": meta,
            "spec": {"template": {"metadata": {"annotations": dict(TPL, **(tpl or {}))},
                                  "spec": {"containers": [{"name": eng + "-exporter"}]}}}}
        self._put(st)

    def params(self, **kv):
        st = self._st()
        st["cms"]["redis-exporter-params"].update(kv)
        self._put(st)

    def dep(self, name="redis-exporter-a"):
        return self._st()["deps"][name]

    def tpl(self, name="redis-exporter-a"):
        return self.dep(name)["spec"]["template"]["metadata"]["annotations"]

    def calls(self):
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def writes(self):
        return [c for c in self.calls() if c["args"][0] in ("patch", "annotate", "set")
                or (c["args"][0] == "rollout" and c["args"][1] in ("pause", "resume", "undo"))]

    def patches(self):
        return [c["args"][c["args"].index("-p") + 1] for c in self.calls() if c["args"][0] == "patch"]

    def clear_log(self):
        self.log.write_text("", encoding="utf-8")

    # ── 실행 ──
    def env(self, fail=None, **extra):
        env = dict(os.environ, PATH=str(self.t / "bin") + os.pathsep + os.environ.get("PATH", ""),
                   FAKE_STATE=fwd(self.state), FAKE_LOG=fwd(self.log), PYTHONUTF8="1", NAMESPACE="ns",
                   BATCH_INTERVAL="0", BATCH_PERCENT="100", ROLLOUT_TIMEOUT="1", ENGINES="redis")
        for k in ("FAKE_FAIL", "FAKE_ROLLOUT_FAIL", "FAKE_FAIL_OWNERSHIP", "DRY_RUN"):
            env.pop(k, None)
        if fail:
            env["FAKE_FAIL"] = fail
        env.update(extra)
        return env

    def _assert_shim(self, env):
        resolved = _run_command(
            [BASH, "-c", 'p="$(command -v kubectl)"; if command -v cygpath >/dev/null 2>&1; then cygpath -w "$p"; else printf "%s\\n" "$p"; fi'],
            env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(Path(resolved.stdout.strip()).resolve(), (self.t / "bin" / "kubectl").resolve())

    def run_sync(self, fail=None, **extra):
        env = self.env(fail, **extra)
        self._assert_shim(env)
        return _run_command([BASH, fwd(self.SH)], env=env, capture_output=True, text=True, timeout=240)

    def sh(self, snippet, fail=None):
        env = self.env(fail)
        self._assert_shim(env)
        script = 'source "%s"; %s' % (fwd(self.lib), snippet)
        return _run_command([BASH, "-c", script], env=env, capture_output=True, text=True, timeout=120)

    def _assert_supported(self):
        # 모든 kubectl 호출은 PATH 맨 앞 shim 이 가로챈다. 미지원 명령(rc 97)이 한 건도 없어야 한다.
        self.assertFalse(Path(str(self.log) + ".unsupported").exists(), "unsupported kubectl call")

    def test_kubectl_resolves_to_shim_only(self):
        self._assert_shim(self.env())


class _PropagateTests(object):
    """루트·installer 공통."""

    def test_override_pair_in_same_merge_patch(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old")
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pt = self.patches()
        self.assertEqual(len(pt), 1, pt)
        ann = json.loads(pt[0])["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(ann["dbops.aws/scrape-interval"], "7s")
        self.assertEqual(ann["dbops.aws/scrape-timeout"], "5s")
        self.assertEqual(ann["custom-metrics/sync-version"], "v7")
        self.assertEqual(set(ann), {"custom-metrics/checksum", "custom-metrics/sync-version",
                                    "dbops.aws/scrape-interval", "dbops.aws/scrape-timeout"})
        self.assertEqual(self.dep()["metadata"]["annotations"]["custom-metrics/sync-status"], "synced")

    def test_unset_removes_template_annotations_with_null(self):
        self.seed(params={"SYNC_VERSION": "v8", "IMAGE": "img:1"}, applied="old",
                  tpl={"dbops.aws/scrape-interval": "7s", "dbops.aws/scrape-timeout": "5s"})
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pt = self.patches()
        self.assertEqual(len(pt), 1, pt)
        ann = json.loads(pt[0])["spec"]["template"]["metadata"]["annotations"]
        self.assertIsNone(ann["dbops.aws/scrape-interval"])
        self.assertIsNone(ann["dbops.aws/scrape-timeout"])
        self.assertNotIn("dbops.aws/scrape-interval", self.tpl())
        self.assertNotIn("dbops.aws/scrape-timeout", self.tpl())

    def test_other_engine_patch_is_byte_identical_to_legacy(self):
        self.seed("mysql", params={"SYNC_VERSION": "v7", "IMAGE": "m:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old")
        p = self.run_sync(ENGINES="mysql")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        m = re.search(r"checksum=([0-9a-f]{16}) version=v7", p.stdout)
        self.assertTrue(m, p.stdout)
        legacy = ('{"spec":{"template":{"metadata":{"annotations":{"custom-metrics/checksum":"%s",'
                  '"custom-metrics/sync-version":"v7"}}}}}' % m.group(1))
        self.assertEqual(self.patches(), [legacy])
        self.assertNotIn("dbops.aws", " ".join(json.dumps(c) for c in self.calls()))

    def test_second_run_is_noop_and_converged(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old")
        self.assertEqual(self.run_sync().returncode, 0)
        self.clear_log()
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.writes(), [])
        self.assertIn("최신 상태", p.stdout)

    def test_no_override_converged_has_no_drift(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1"}, applied="old")
        self.assertEqual(self.run_sync().returncode, 0)
        self.clear_log()
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.writes(), [])
        self.assertNotIn("SCRAPE annotation 불일치", p.stdout)

    def test_drift_resyncs_even_when_checksum_matches(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old")
        self.assertEqual(self.run_sync().returncode, 0)
        st = self._st()
        st["deps"]["redis-exporter-a"]["spec"]["template"]["metadata"]["annotations"].pop("dbops.aws/scrape-timeout")
        self._put(st)
        self.clear_log()
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("SCRAPE annotation 불일치", p.stdout)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual((self.tpl()["dbops.aws/scrape-interval"], self.tpl()["dbops.aws/scrape-timeout"]), ("7s", "5s"))

    def test_stale_annotation_after_unset_is_removed_even_if_checksum_matches(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1"}, applied="old")
        self.assertEqual(self.run_sync().returncode, 0)
        st = self._st()
        st["deps"]["redis-exporter-a"]["spec"]["template"]["metadata"]["annotations"]["dbops.aws/scrape-interval"] = "3s"
        self._put(st)
        self.clear_log()
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("dbops.aws/scrape-interval", self.tpl())

    def test_params_read_failure_stops_engine_without_changes(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old")
        p = self.run_sync(fail="jsonpath={.data.SCRAPE_INTERVAL}")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.writes(), [])
        self.assertIn("SCRAPE 설정 조회/검증 실패", p.stdout)
        self.assertNotIn("dbops.aws/scrape-interval", self.tpl())

    def test_invalid_values_stop_engine_without_changes(self):
        for bad in ({"SCRAPE_INTERVAL": "7s"}, {"SCRAPE_TIMEOUT": "5s"}, {"SCRAPE_INTERVAL": "7s;ls", "SCRAPE_TIMEOUT": "5s"},
                    {"SCRAPE_INTERVAL": "0s", "SCRAPE_TIMEOUT": "5s"}, {"SCRAPE_INTERVAL": "61s", "SCRAPE_TIMEOUT": "5s"}, {"SCRAPE_INTERVAL": "1000s", "SCRAPE_TIMEOUT": "5s"},
                    {"SCRAPE_INTERVAL": "7", "SCRAPE_TIMEOUT": "5s"}, {"SCRAPE_INTERVAL": "5s", "SCRAPE_TIMEOUT": "7s"}):
            self.setUp_fresh()
            self.seed(params=dict({"SYNC_VERSION": "v7", "IMAGE": "img:1"}, **bad), applied="old")
            p = self.run_sync()
            self.assertEqual(p.returncode, 1, (bad, p.stdout, p.stderr))
            self.assertEqual(self.writes(), [], bad)
            self.assertEqual(self.dep()["metadata"]["annotations"]["custom-metrics/applied-checksum"], "old", bad)

    def setUp_fresh(self):
        self.state.write_text(json.dumps({"cms": {}, "deps": {}}), encoding="utf-8")
        self.clear_log()

    def test_drift_query_failure_defers_without_changes(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old")
        self.assertEqual(self.run_sync().returncode, 0)
        self.clear_log()
        p = self.run_sync(fail="scrape-interval")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.writes(), [])
        self.assertIn("SCRAPE annotation 조회 실패", p.stdout)

    def test_non_redis_never_queries_scrape(self):
        self.seed("mysql", params={"SYNC_VERSION": "v7", "IMAGE": "m:1"}, applied="old")
        p = self.run_sync(ENGINES="mysql")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("SCRAPE", p.stdout)
        self.assertFalse([c for c in self.calls() if "scrape" in json.dumps(c).lower()])

    def test_dry_run_makes_no_changes_but_reports_drift(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old")
        p = self.run_sync(DRY_RUN="true")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.writes(), [])
        self.assertNotIn("dbops.aws/scrape-interval", self.tpl())

    def test_set_e_safe_for_no_drift_and_non_redis(self):
        # 이후 스크립트가 set -e 로 바뀌어도 scrape_drift 의 rc=1(일치/해당없음)이 중단 사유가 되지 않는다
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1"}, applied="old")
        self.assertEqual(self.run_sync().returncode, 0)
        self.seed("mysql", params={"SYNC_VERSION": "v7", "IMAGE": "m:1"}, applied="old")
        self.assertEqual(self.run_sync(ENGINES="mysql").returncode, 0)
        for eng in ("redis", "mysql"):
            p = self.sh("set -e; NAMESPACE=ns; sync_engine %s; echo REACHED_END rc=$?" % eng)
            self.assertIn("REACHED_END rc=0", p.stdout, (eng, p.stdout, p.stderr))
            self.assertIn("최신 상태", p.stdout, eng)

    # ── 헬퍼 단위 ──
    def test_scrape_read_table(self):
        good = [({}, "|"), ({"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, "7s|5s"),
                ({"SCRAPE_INTERVAL": "5s", "SCRAPE_TIMEOUT": "5s"}, "5s|5s"), ({"SCRAPE_INTERVAL": "60s", "SCRAPE_TIMEOUT": "1s"}, "60s|1s")]
        bad = [{"SCRAPE_INTERVAL": "7s"}, {"SCRAPE_TIMEOUT": "5s"}, {"SCRAPE_INTERVAL": "07s", "SCRAPE_TIMEOUT": "5s"},
               {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "8s"}, {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "$(id)s"},
               {"SCRAPE_INTERVAL": "7m", "SCRAPE_TIMEOUT": "5s"}]
        for data, want in good:
            self.setUp_fresh()
            self.seed(params=dict({"SYNC_VERSION": "v1"}, **data))
            p = self.sh('NAMESPACE=ns; scrape_read redis; rc=$?; echo "$SCRAPE_IV|$SCRAPE_TO"; echo "rc=$rc"')
            self.assertEqual(p.stdout.split(), [want, "rc=0"], (data, p.stdout, p.stderr))
        for data in bad:
            self.setUp_fresh()
            self.seed(params=dict({"SYNC_VERSION": "v1"}, **data))
            p = self.sh('NAMESPACE=ns; scrape_read redis; rc=$?; echo "$SCRAPE_IV|$SCRAPE_TO"; echo "rc=$rc"')
            self.assertEqual(p.stdout.split(), ["|", "rc=1"], (data, p.stdout, p.stderr))
        p = self.sh('NAMESPACE=ns; scrape_read mysql; echo "rc=$? [$SCRAPE_IV]"')
        self.assertEqual(p.stdout.strip(), "rc=0 []")
        self.assertEqual([c for c in self.calls() if c["args"][0] == "get" and "mysql" in json.dumps(c)], [])

    def test_scrape_annot_json_is_valid_json_fragment(self):
        p = self.sh('SCRAPE_IV=7s; SCRAPE_TO=5s; scrape_annot_json redis')
        self.assertEqual(json.loads('{"a":"b"%s}' % p.stdout), {"a": "b", "dbops.aws/scrape-interval": "7s", "dbops.aws/scrape-timeout": "5s"})
        p = self.sh('SCRAPE_IV=""; SCRAPE_TO=""; scrape_annot_json redis')
        self.assertEqual(json.loads('{"a":"b"%s}' % p.stdout), {"a": "b", "dbops.aws/scrape-interval": None, "dbops.aws/scrape-timeout": None})
        p = self.sh('SCRAPE_IV=7s; SCRAPE_TO=5s; scrape_annot_json mysql')
        self.assertEqual(p.stdout, "")


class RootPropagateTest(_PropagateTests, _Harness):
    SH = ROOT_SH

    def test_baseline_without_override_is_unchanged(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1"})
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.patches(), [])
        self.assertEqual(self.dep()["metadata"]["annotations"]["custom-metrics/sync-status"], "baseline")

    def test_baseline_with_override_syncs_instead_of_recording_baseline(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("SCRAPE annotation 불일치", p.stdout)
        self.assertNotIn("baseline 기록", p.stdout)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(self.dep()["metadata"]["annotations"]["custom-metrics/sync-status"], "synced")
        self.assertEqual(self.tpl()["dbops.aws/scrape-interval"], "7s")

    def test_baseline_with_matching_annotation_still_baseline_only(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"},
                  tpl={"dbops.aws/scrape-interval": "7s", "dbops.aws/scrape-timeout": "5s"})
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.patches(), [])
        self.assertEqual(self.dep()["metadata"]["annotations"]["custom-metrics/sync-status"], "baseline")


class InstallerPropagateTest(_PropagateTests, _Harness):
    SH = INST_SH

    def test_missing_applied_checksum_syncs_with_override(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(self.tpl()["dbops.aws/scrape-interval"], "7s")

    def test_manual_redis_and_valkey_roll_only_checksum_without_image_or_env(self):
        for name in ("manual-redis-exporter-r1", "manual-valkey-exporter-v1"):
            self.setUp_fresh()
            self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "central:wrong", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"},
                      applied="old", labels={"managed-by": "dbops-manual", "exporter-type": "redis"}, name=name)
            p = self.run_sync()
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.tpl(name)["dbops.aws/scrape-interval"], "7s")
            self.assertEqual(self.tpl(name)["dbops.aws/scrape-timeout"], "5s")
            self.assertFalse([c for c in self.calls() if c["args"][0] == "set"], self.calls())
            self.assertEqual(len(self.patches()), 1)

    def test_manual_untrusted_label_does_not_match_and_failed_read_changes_nothing(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"},
                  applied="old", labels={"managed-by": "dbops-manual", "exporter-type": "mysql"}, name="fake-manual-mysql")
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(self.writes())
        self.setUp_fresh()
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"},
                  applied="old", labels={"managed-by": "dbops-manual", "exporter-type": "redis"}, name="manual-redis-exporter-r1")
        p = self.run_sync(FAKE_FAIL_OWNERSHIP="1")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertFalse([c for c in self.calls() if c["args"][0] in ("set", "patch")])
        self.assertNotIn("dbops.aws/scrape-interval", self.tpl("manual-redis-exporter-r1"))

    def test_auto_discovery_exporter_receives_the_pair(self):
        self.seed(params={"SYNC_VERSION": "v7", "IMAGE": "img:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}, applied="old",
                  labels={"managed-by": "auto-discovery", "exporter-type": "redis"}, name="redis-ad-1")
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.tpl("redis-ad-1")["dbops.aws/scrape-interval"], "7s")


class ParityTest(unittest.TestCase):
    """두 사본은 기존 차이를 유지하고 F1 블록만 동일하게 추가된다."""

    @staticmethod
    def _blocks(text):
        out, cur = [], None
        for ln in text.splitlines():
            if ln.strip() == BEGIN:
                cur = [ln]
            elif ln.strip() == END and cur is not None:
                cur.append(ln)
                out.append("\n".join(cur))
                cur = None
            elif cur is not None:
                cur.append(ln)
        return out

    @staticmethod
    def _strip(text):
        out, skip = [], False
        for ln in text.splitlines():
            if ln.strip() == BEGIN:
                skip = True
                continue
            if ln.strip() == END:
                skip = False
                continue
            if not skip:
                out.append(ln)
        return "\n".join(out)

    def test_f1_blocks_identical_in_both_copies(self):
        r, i = self._blocks(ROOT_SH.read_text(encoding="utf-8")), self._blocks(INST_SH.read_text(encoding="utf-8"))
        self.assertEqual(len(r), 4)
        self.assertEqual(r, i)

    def test_existing_differences_preserved(self):
        r = self._strip(ROOT_SH.read_text(encoding="utf-8"))
        i = self._strip(INST_SH.read_text(encoding="utf-8"))
        for needle in ('NAMESPACE="${NAMESPACE:-observability}"', "baseline 기록 (최초 배포", "timeout 20 kubectl get deployments"):
            self.assertIn(needle, r, needle)
            self.assertNotIn(needle, i, needle)
        for needle in ('NAMESPACE="${NAMESPACE:-db-monitoring}"', "적용 버전 미확인", "--request-timeout=20s",
                       'echo "managed-by=auto-discovery,exporter-type=$1"', "|| return 1"):
            self.assertIn(needle, i, needle)
            self.assertNotIn(needle, r, needle)
        # 패치 JSON 의 기존 부분은 양쪽 동일(스크립트 본문에서 변경된 줄은 ${sc_json} 하나)
        for text in (ROOT_SH.read_text(encoding="utf-8"), INST_SH.read_text(encoding="utf-8")):
            self.assertEqual(text.count("${sc_json}"), 1)

    def test_scripts_still_pass_syntax_check(self):
        if not BASH:
            self.skipTest("bash not available")
        for sh in (ROOT_SH, INST_SH):
            p = _run_command([BASH, "-n", fwd(sh)], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
