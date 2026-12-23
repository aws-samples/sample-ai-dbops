"""central-sync.sh(루트/installer) redis SCRAPE_* 시험 — bash + fake kubectl/python3 shim(네트워크·실제 kubectl 0).

실행: PYTHONUTF8=1 python scripts/tests/test_central_sync_redis_scrape.py   (bash 필요, 없으면 skip. BASH_EXE 로 지정 가능)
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
ROOT_SH = SCRIPTS / "central-sync.sh"
INST_SH = PRODUCT / "installer" / "scripts" / "central-sync.sh"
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


def fwd(p):
    return str(p).replace("\\", "/")


FAKE_KUBECTL = r'''
import json, os, re, sys
args = sys.argv[1:]
stdin = sys.stdin.read() if ("-f" in args and "-" in args) else ""
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": args, "stdin": stdin}, ensure_ascii=False) + "\n")
sp = os.environ["FAKE_STATE"]
state = json.load(open(sp, encoding="utf-8"))
cms = state.setdefault("cms", {})
ns = args[args.index("-n") + 1] if "-n" in args else "default"


def save():
    json.dump(state, open(sp, "w", encoding="utf-8"))


def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


cmd = args[0] if args else ""
if cmd == "get" and args[1] == "deployments":
    out(json.dumps({"items": []}))
    sys.exit(0)
if cmd == "get" and args[1] == "configmap" and "-l" in args:
    selector = args[args.index("-l") + 1]
    if selector != "custom-metrics/history-of=redis":
        sys.exit(96)
    items = [{"metadata": {"name": key.split("/", 1)[1], "annotations": value.get("annotations", {})}}
             for key, value in cms.items() if key.startswith(ns + "/redis-exporter-history-")]
    out(json.dumps({"items": items}))
    sys.exit(0)
if cmd == "get" and args[1] == "configmap":
    key = ns + "/" + args[2]
    jp = args[args.index("-o") + 1] if "-o" in args else ""
    fail = os.environ.get("FAKE_FAIL_GET")
    if fail and fail in jp:
        sys.stderr.write("fake: Unable to connect to the server\n")
        sys.exit(1)
    if key not in cms:
        if "--ignore-not-found" in args:
            sys.exit(0)
        sys.stderr.write('Error from server (NotFound): configmaps "%s" not found\n' % args[2])
        sys.exit(1)
    if jp == "json":
        out(json.dumps({"metadata": {"name": args[2]}, "data": cms[key]["data"]}))
        sys.exit(0)
    m = re.fullmatch(r"jsonpath=\{\.data\.([A-Za-z0-9_.-]+)\}", jp)
    if not m:
        sys.stderr.write("fake: unsupported output %r\n" % jp)
        sys.exit(98)
    out(cms[key]["data"].get(m.group(1), ""))
    sys.exit(0)
if cmd == "create" and args[1] == "configmap":
    data = {}
    for a in args:
        if a.startswith("--from-literal="):
            k, _, v = a[len("--from-literal="):].partition("=")
            data[k] = v
    out(json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": args[2]}, "data": data}))
    sys.exit(0)
if cmd == "apply":
    source = args[args.index("-f") + 1]
    obj = json.loads(stdin if source == "-" else open(source, encoding="utf-8").read())
    key = ns + "/" + obj["metadata"]["name"]
    if os.environ.get("FAKE_FAIL_APPLY") == key:
        sys.stderr.write("fake: configmap restore refused\n")
        sys.exit(1)
    st = cms.get(key, {"data": {}, "last_applied": []})
    kept = {k: v for k, v in st["data"].items() if k not in st["last_applied"]}
    new = obj.get("data", {})
    kept.update(new)
    cms[key] = {"data": kept, "last_applied": sorted(new)}
    save()
    sys.exit(0)
if cmd == "patch" and args[1] == "configmap":
    key = ns + "/" + args[2]
    if key not in cms:
        sys.stderr.write("fake: patch on missing configmap\n")
        sys.exit(1)
    body = json.loads(args[args.index("-p") + 1])
    for k, v in body.get("data", {}).items():
        if v is None:
            cms[key]["data"].pop(k, None)
        else:
            cms[key]["data"][k] = v
    save()
    sys.exit(0)
sys.stderr.write("fake kubectl: unexpected command %r\n" % args)
sys.exit(97)
'''

CFG = """\
tiers:
  realtime:
    unit: seconds
    interval: 10
  standard:
    unit: minutes
    interval: 1
  deep:
    unit: hours
    interval: 1
%s"""


@unittest.skipUnless(BASH, "bash not available")
class _Harness(unittest.TestCase):
    SH = ROOT_SH

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.t = Path(self._tmp.name)
        (self.t / "bin").mkdir()
        (self.t / "bin" / "fake_kubectl.py").write_text(FAKE_KUBECTL, encoding="utf-8")
        for name, body in (("kubectl", 'exec "%s" "%s" "$@"\n' % (fwd(sys.executable), fwd(self.t / "bin" / "fake_kubectl.py"))),
                           ("python3", 'exec "%s" "$@"\n' % fwd(sys.executable))):
            p = self.t / "bin" / name
            p.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
            p.chmod(0o755)
        self.state = self.t / "state.json"
        self.log = self.t / "calls.jsonl"
        self.log.write_text("", encoding="utf-8")
        self.state.write_text(json.dumps({"cms": {}}), encoding="utf-8")
        # 고정 REPO_DIR: 실제 dbops-intervals.py + lib 와 시험용 설정만 둔다
        self.repo = self.t / "repo"
        (self.repo / "custom-metrics").mkdir(parents=True)
        (self.repo / "scripts").mkdir()
        shutil.copy(SCRIPTS / "dbops-intervals.py", self.repo / "scripts" / "dbops-intervals.py")
        shutil.copytree(SCRIPTS / "lib" / "dbops_intervals", self.repo / "scripts" / "lib" / "dbops_intervals",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.set_config("")
        text = self.SH.read_text(encoding="utf-8")
        cut = text.rindex('\ncase "${1:-}" in\n')
        self.lib = self.t / "central-sync-lib.sh"
        self.lib.write_text(text[:cut] + "\n", encoding="utf-8", newline="\n")

    def set_config(self, engine_tiers):
        (self.repo / "custom-metrics" / "monitoring-config.yaml").write_text(CFG % engine_tiers, encoding="utf-8", newline="\n")

    def set_cm(self, name, data, last_applied=None, ns="ns", annotations=None):
        st = json.loads(self.state.read_text(encoding="utf-8"))
        st["cms"][ns + "/" + name] = {"data": dict(data), "last_applied": list(last_applied or []),
                                          "annotations": dict(annotations or {})}
        self.state.write_text(json.dumps(st), encoding="utf-8")

    def cm(self, name, ns="ns"):
        st = json.loads(self.state.read_text(encoding="utf-8"))
        return st["cms"].get(ns + "/" + name, {}).get("data")

    def calls(self):
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def writes(self):
        return [c for c in self.calls() if c["args"][0] in ("create", "apply", "patch")]

    def _assert_shim(self, env):
        resolved = _run_command(
            [BASH, "-c", 'p="$(command -v kubectl)"; if command -v cygpath >/dev/null 2>&1; then cygpath -w "$p"; else printf "%s\\n" "$p"; fi'],
            env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(Path(resolved.stdout.strip()).resolve(), (self.t / "bin" / "kubectl").resolve())

    def sh(self, snippet, fail_get=None, fail_apply=None):
        env = dict(os.environ, PATH=str(self.t / "bin") + os.pathsep + os.environ.get("PATH", ""),
                   FAKE_STATE=fwd(self.state), FAKE_LOG=fwd(self.log), PYTHONUTF8="1", NAMESPACE="ns", USER="tester")
        env.pop("FAKE_FAIL_GET", None)
        env.pop("FAKE_FAIL_APPLY", None)
        if fail_apply:
            env["FAKE_FAIL_APPLY"] = fail_apply
        if fail_get:
            env["FAKE_FAIL_GET"] = fail_get
        self._assert_shim(env)
        script = 'source "%s"; REPO_DIR="%s"; %s' % (fwd(self.lib), fwd(self.repo), snippet)
        proc = _run_command([BASH, "-c", script], env=env, capture_output=True, text=True, timeout=120)
        return proc

    PARAMS = "redis-exporter-params"


class _KeepModeTests(object):
    """루트·installer 공통: keep(기본) 모드 동작."""

    def test_rollback_restores_snapshot_scrape_pair_and_stops_on_restore_failure(self):
        snapshot = {"SYNC_VERSION": "v1", "IMAGE": "snapshot:1",
                    "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"}
        current = {"SYNC_VERSION": "v2", "IMAGE": "current:2",
                   "SCRAPE_INTERVAL": "19s", "SCRAPE_TIMEOUT": "17s"}
        document = {"metadata": {"name": self.PARAMS}, "data": snapshot}
        self.set_config("engine_tiers:\n  redis: {realtime: 11}\n")
        self.set_cm("redis-exporter-history-v1", {self.PARAMS + ".json": json.dumps(document)},
                    annotations={"custom-metrics/version-raw": "v1"})
        for fail in (False, True):
            with self.subTest(restore_fails=fail):
                self.set_cm(self.PARAMS, current, last_applied=list(current))
                self.log.write_text("", encoding="utf-8")
                result = self.sh("cmd_rollback redis v1", fail_apply="ns/" + self.PARAMS if fail else None)
                calls = self.calls()
                restores = [i for i, call in enumerate(calls)
                            if call["args"][0] == "apply" and call["args"][call["args"].index("-f") + 1] != "-"]
                creates = [i for i, call in enumerate(calls) if call["args"][:2] == ["create", "configmap"]]
                self.assertEqual(len(restores), 1, result.stderr)
                if fail:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertEqual(creates, [])
                    self.assertEqual(self.cm(self.PARAMS), current)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(len(creates), 1)
                    self.assertLess(restores[0], creates[0])
                    data = self.cm(self.PARAMS)
                    self.assertEqual({key: data[key] for key in snapshot}, dict(snapshot, SYNC_VERSION="rollback-to-v1"))
                    self.assertEqual(data["PUBLISHED_BY"], "tester")
                    self.assertRegex(data["PUBLISHED_AT"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
                    self.assertIn("--from-literal=SCRAPE_INTERVAL=7s", calls[creates[0]]["args"])
                    self.assertIn("--from-literal=SCRAPE_TIMEOUT=5s", calls[creates[0]]["args"])

    def test_keep_preserves_scrape_and_updates_image(self):
        self.set_cm(self.PARAMS, {"SYNC_VERSION": "v0", "IMAGE": "old:1", "SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})
        p = self.sh('set_params redis image-x img:2')
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.cm(self.PARAMS)
        self.assertEqual((d["SCRAPE_INTERVAL"], d["SCRAPE_TIMEOUT"], d["IMAGE"], d["SYNC_VERSION"]),
                         ("7s", "5s", "img:2", "image-x"))

    def test_keep_without_values_adds_nothing(self):
        self.set_cm(self.PARAMS, {"SYNC_VERSION": "v0", "IMAGE": "old:1"})
        p = self.sh('set_params redis env-1')
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.cm(self.PARAMS)
        self.assertNotIn("SCRAPE_INTERVAL", d)
        self.assertNotIn("SCRAPE_TIMEOUT", d)
        self.assertFalse([c for c in self.calls() if c["args"][0] == "patch"])

    def test_keep_missing_configmap_ok(self):
        p = self.sh('set_params redis initial')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("SCRAPE_INTERVAL", self.cm(self.PARAMS))

    def test_keep_half_pair_fails_without_writes(self):
        self.set_cm(self.PARAMS, {"SCRAPE_INTERVAL": "7s"})
        p = self.sh('set_params redis env-1')
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.cm(self.PARAMS), {"SCRAPE_INTERVAL": "7s"})

    def test_keep_invalid_values_fail_without_writes(self):
        for bad in ({"SCRAPE_INTERVAL": "7s;ls", "SCRAPE_TIMEOUT": "5s"}, {"SCRAPE_INTERVAL": "0s", "SCRAPE_TIMEOUT": "5s"},
                    {"SCRAPE_INTERVAL": "7", "SCRAPE_TIMEOUT": "5s"}, {"SCRAPE_INTERVAL": "1000s", "SCRAPE_TIMEOUT": "5s"},
                    {"SCRAPE_INTERVAL": "5s", "SCRAPE_TIMEOUT": "7s"}):
            self.set_cm(self.PARAMS, bad)
            self.log.write_text("", encoding="utf-8")
            p = self.sh('set_params redis env-1')
            self.assertNotEqual(p.returncode, 0, bad)
            self.assertEqual(self.writes(), [], bad)

    def test_keep_read_failure_is_not_swallowed(self):
        self.set_cm(self.PARAMS, {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})
        p = self.sh('set_params redis env-1', fail_get="SCRAPE")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.cm(self.PARAMS)["SCRAPE_INTERVAL"], "7s")

    def test_other_engines_never_touch_scrape(self):
        for eng in ("mysql", "postgresql", "sqlserver", "oracle"):
            self.set_cm("%s-exporter-params" % eng, {"IMAGE": "x:1"})
            p = self.sh("set_params %s env-1" % eng)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn("SCRAPE_INTERVAL", self.cm("%s-exporter-params" % eng))
        self.assertFalse([c for c in self.calls() if "SCRAPE" in json.dumps(c)])
        self.assertFalse([c for c in self.calls() if c["args"][0] == "patch"])

    def test_scrape_kv_ok_table(self):
        good = ["SCRAPE_INTERVAL=7s", "SCRAPE_TIMEOUT=60s", "SCRAPE_INTERVAL=1s"]
        bad = ["SCRAPE_X=7s", "SCRAPE_INTERVAL=0s", "SCRAPE_INTERVAL=07s", "SCRAPE_INTERVAL=61s", "SCRAPE_INTERVAL=999s", "SCRAPE_INTERVAL=1000s", "SCRAPE_INTERVAL=7",
               "SCRAPE_INTERVAL=7s;ls", "SCRAPE_INTERVAL=$(id)s", "SCRAPE_INTERVAL=7m", "SCRAPE_INTERVAL=", "SCRAPE_INTERVAL=-7s"]
        for kv in good:
            self.assertEqual(self.sh("scrape_kv_ok '%s'" % kv).returncode, 0, kv)
        for kv in bad:
            self.assertNotEqual(self.sh("scrape_kv_ok '%s'" % kv).returncode, 0, kv)

    def test_non_scrape_lines_in_existing_args_unchanged(self):
        self.set_cm(self.PARAMS, {"IMAGE": "keepme:9"})
        p = self.sh("set_params redis rollback-to-v1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.cm(self.PARAMS)["IMAGE"], "keepme:9")


class RootCentralSyncTest(_KeepModeTests, _Harness):
    SH = ROOT_SH

    def test_config_publishes_pair(self):
        self.set_config("engine_tiers:\n  redis:\n    realtime: 7\n")
        self.set_cm(self.PARAMS, {"IMAGE": "img:1", "SYNC_VERSION": "v0"})
        p = self.sh('set_params redis v1 "" config')
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.cm(self.PARAMS)
        self.assertEqual((d["SCRAPE_INTERVAL"], d["SCRAPE_TIMEOUT"], d["IMAGE"], d["SYNC_VERSION"]),
                         ("7s", "5s", "img:1", "v1"))

    def test_config_unset_removes_tracked_and_untracked_keys(self):
        self.set_config("engine_tiers:\n  redis:\n    realtime: 7\n")
        self.assertEqual(self.sh('set_params redis v1 "" config').returncode, 0)
        self.assertIn("SCRAPE_INTERVAL", self.cm(self.PARAMS))
        self.set_config("")
        p = self.sh('set_params redis v2 "" config')
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.cm(self.PARAMS)
        self.assertNotIn("SCRAPE_INTERVAL", d)
        self.assertNotIn("SCRAPE_TIMEOUT", d)
        # 다른 도구가 넣어 last-applied 에 없는 키도 제거(명시 null patch)
        self.set_cm(self.PARAMS, {"SCRAPE_INTERVAL": "9s", "SCRAPE_TIMEOUT": "7s", "IMAGE": "i"}, last_applied=["IMAGE"])
        p = self.sh('set_params redis v3 "" config')
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.cm(self.PARAMS)
        self.assertNotIn("SCRAPE_INTERVAL", d)
        self.assertEqual(d["IMAGE"], "i")

    def test_config_invalid_blocks_all_writes(self):
        for et in ("engine_tiers:\n  redis:\n    realtime: 99\n", "engine_tiers:\n  redis:\n    realtime: 7\n    standard: 1\n",
                   "engine_tiers:\n  redis:\n    deep: 1\n"):
            self.set_config(et)
            self.set_cm(self.PARAMS, {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})
            self.log.write_text("", encoding="utf-8")
            p = self.sh('set_params redis v1 "" config')
            self.assertNotEqual(p.returncode, 0, et)
            self.assertEqual(self.writes(), [], et)
            self.assertEqual(self.cm(self.PARAMS)["SCRAPE_INTERVAL"], "7s")

    def test_config_for_other_engines_ignores_redis_section(self):
        self.set_config("engine_tiers:\n  redis:\n    realtime: 7\n")
        self.set_cm("mysql-exporter-params", {"IMAGE": "m:1"})
        p = self.sh('set_params mysql v1 "" config')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("SCRAPE_INTERVAL", self.cm("mysql-exporter-params"))
        self.assertFalse([c for c in self.calls() if c["args"][0] == "patch"])

    def test_unknown_mode_rejected(self):
        p = self.sh('set_params redis v1 "" bogus')
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.writes(), [])

    def test_publish_precheck_and_callsites(self):
        text = ROOT_SH.read_text(encoding="utf-8")
        self.assertIn('set_params "$eng" "$ver" "$img" config', text)
        self.assertIn('set_params "$eng" "initial" "" config', text)
        pub = text[text.index("cmd_publish() {"):text.index("cmd_set_env()")]
        self.assertLess(pub.index("scrape_params_from_config"), pub.index('snapshot "$eng" "pre-${ver}"'))
        # keep 호출부는 mode 인자를 주지 않는다(set-env/set-image/rollback)
        for needle in ('set_params "$e" "env-$(date -u +%Y%m%d-%H%M%S)"', 'set_params "$1" "image-$(date -u +%Y%m%d-%H%M%S)" "$2"',
                       'set_params "$eng" "rollback-to-${rv}"'):
            line = [ln for ln in text.splitlines() if needle in ln]
            self.assertTrue(line, needle)
            self.assertNotIn(" config", line[0].split(needle, 1)[1].split(";")[0], needle)


class InstallerCentralSyncTest(_KeepModeTests, _Harness):
    SH = INST_SH

    def test_installer_has_no_config_mode_and_keeps_namespace_default(self):
        text = INST_SH.read_text(encoding="utf-8")
        self.assertNotIn("scrape_params_from_config", text)
        self.assertIn('NAMESPACE="${NAMESPACE:-db-monitoring}"', text)
        self.assertNotIn('NAMESPACE="${NAMESPACE:-observability}"', text)

    def test_root_and_installer_keep_their_existing_differences(self):
        r, i = ROOT_SH.read_text(encoding="utf-8"), INST_SH.read_text(encoding="utf-8")
        self.assertIn('NAMESPACE="${NAMESPACE:-observability}"', r)
        self.assertIn("__KUBECTL_VERSION__", i)
        self.assertNotIn("__KUBECTL_VERSION__", r)
        self.assertIn("render", r[r.index("build_query_cms()"):r.index("cmd_install()")])
        self.assertNotIn("dbops-intervals.py", i)


if __name__ == "__main__":
    unittest.main()
