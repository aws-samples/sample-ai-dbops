"""daily-reporting-sync.sh with a stub kubectl: cluster pin is fail-closed, every kubectl call carries
--context, no real cluster is contacted."""
import functools
import base64, hashlib, os, shlex, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path


def _run_argv(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))

ROOT = Path(__file__).resolve().parents[2]
_BB = Path.home() / ".aki/bin/busybox.exe"
BASH = [str(_BB), "bash"] if _BB.exists() else None
CA = base64.b64encode(b"test-ca").decode()
CA_SHA = hashlib.sha256(b"test-ca").hexdigest()


@unittest.skipUnless(BASH, "bash required")
class SyncPin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp")))
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        agent = self.base / "repo/ai-agent"
        for rel in ("setup/daily-reporting-sync.sh",):
            (agent / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / "ai-agent" / rel, agent / rel)
        shutil.copytree(ROOT / "ai-agent/daily", agent / "daily", ignore=shutil.ignore_patterns("__pycache__"))
        (agent / "config").mkdir()
        for name in ("daily-reporting.yaml", "ai-daily.yaml"):
            shutil.copy(ROOT / "ai-agent/config" / name, agent / "config" / name)
        self.agent = agent
        self.log = self.base / "kubectl.log"
        self.stub = self.base / "bin"
        self.stub.mkdir()
        self.canary = self.base / "real-kubectl-called"
        fake_binary = self.stub / "kubectl"
        fake_binary.write_text('#!/bin/sh\nprintf called > "$STUB_CANARY"\nexit 97\n', encoding="utf-8", newline="\n")
        fake_binary.chmod(0o755)
        self.guard = self.base / "kubectl-guard.sh"
        self.guard.write_text(r"""python3() { "$TEST_PYTHON" "$@"; }
kubectl() {
  printf '%s\n' "$*" >> "$STUB_LOG"
  case " $* " in
    *"config current-context"*)
      if [ "${STUB_FLIP_AFTER_APPLY:-0}" = 1 ] && [ -f "$STUB_LOG.applied" ]; then echo flipped; else echo "${STUB_CONTEXT:-ctx-a}"; fi;;
    *"certificate-authority-data"*) echo "${STUB_CA:-$STUB_DEFAULT_CA}";;
    *"clusters[0].cluster.server"*) echo "${STUB_SERVER:-https://api.a}";;
    *" get configmap "*)
      case " $* " in
        *" -o json "*|*" -o jsonpath="*) python3 - "$STUB_REPORTING_FILE" "$STUB_LEGACY_FILE" "$*" <<'STUB_JSON'
import base64, json, os, sys
reporting = base64.b64decode(os.environ["STUB_REPORTING_B64"]) if os.environ.get("STUB_REPORTING_B64") else open(sys.argv[1], "rb").read()
legacy = base64.b64decode(os.environ["STUB_LEGACY_B64"]) if os.environ.get("STUB_LEGACY_B64") else open(sys.argv[2], "rb").read()
if "jsonpath" in sys.argv[3]:
    sys.stdout.buffer.write(reporting if "daily-reporting" in sys.argv[3] else legacy)
else:
    print(json.dumps({"data": {"daily-reporting.yaml": reporting.decode("utf-8"), "ai-daily.yaml": legacy.decode("utf-8")}}))
STUB_JSON
          ;;
        *) echo configmap/ai-daily-reporting-config;;
      esac;;
    *" create configmap "*)
      [ "${STUB_CREATE_FAIL:-0}" = 1 ] && return 6
      for arg do
        case "$arg" in
          --from-file=daily-reporting.yaml=*)
            source_file="${arg#--from-file=daily-reporting.yaml=}"
            cp "$source_file" "$STUB_LOG.snapshot"
            printf '%s\n' "$source_file" > "$STUB_LOG.source";;
        esac
      done
      printf 'kind: ConfigMap\n';;
    *" apply "*)
      [ "${STUB_EARLY_ABORT:-0}" = 1 ] && return 7
      cat >/dev/null
      : > "$STUB_LOG.applied"
      [ "${STUB_APPLY_FAIL:-0}" = 1 ] && return 4;;
    *) printf 'unrecognized kubectl operation\n' >&2; return 97;;
  esac
  return 0
}
""", encoding="utf-8", newline="\n")
        self.pin = self.base / "pin.env"
        self.pin.write_text("KUBE_CONTEXT=ctx-a\nKUBE_SERVER=https://api.a\nKUBE_CA_SHA256=%s\n" % CA_SHA)

    def bash(self, command, *, env=None, cwd=None):
        e = dict(os.environ, PYTHONUTF8="1", PYTHONPATH="",
                 TEST_PYTHON=Path(sys.executable).as_posix(), STUB_LOG=self.log.as_posix(),
                 STUB_REPORTING_FILE=(self.agent / "config/daily-reporting.yaml").as_posix(),
                 STUB_LEGACY_FILE=(self.agent / "config/ai-daily.yaml").as_posix(),
                 STUB_CANARY=self.canary.as_posix(), STUB_DEFAULT_CA=CA, **(env or {}))
        e["PATH"] = str(self.stub)
        safe = 'command -v kubectl.exe >/dev/null && exit 93; source "$STUB_GUARD"; '
        result = _run_argv([*BASH, "-c", safe + command, (self.agent / "setup/daily-reporting-sync.sh").as_posix()],
                                capture_output=True, text=True, env={**e, "STUB_GUARD":self.guard.as_posix()},
                                cwd=str(cwd or self.agent))
        self.assertNotEqual(result.returncode, 93, "kubectl.exe reachable: " + result.stderr)
        self.assertFalse(self.canary.exists(), "kubectl binary was invoked")
        return result

    def run_sync(self, *args, pin=True, **env):
        quoted = ' '.join(shlex.quote(str(x)) for x in args)
        e = dict(DBOPS_KUBE_PIN_FILE=str(self.pin if pin else self.base / "missing.env"), **env)
        return self.bash('set -- ' + quoted + '; source "$SYNC_SCRIPT"',
                         env={**e, "SYNC_SCRIPT":(self.agent / "setup/daily-reporting-sync.sh").as_posix()})

    def version(self):
        h = hashlib.sha256()
        for n in ("daily-reporting.yaml", "ai-daily.yaml"):
            h.update((self.agent / "config" / n).read_bytes() + b"\0")
        return "console-" + h.hexdigest()[:32]

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_only_the_stub_kubectl_is_reachable(self):
        e = dict(os.environ, PATH=str(self.stub))
        result = _run_argv([*BASH, "-c", "command -v kubectl; command -v kubectl.exe || echo none"],
                                capture_output=True, text=True, env=e)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout.splitlines()
        self.assertEqual(Path(out[0]).resolve(), (self.stub / "kubectl").resolve())
        self.assertEqual(out[1:], ["none"])
        self.assertFalse(self.canary.exists())

    def test_host_rejection_touches_no_kubectl_even_with_matching_pin(self):
        r = self.run_sync("publish", "--version", self.version(), DBOPS_KUBE_PIN_REJECTED="1")
        self.assertEqual(r.returncode, 6, r.stderr)
        self.assertEqual(self.calls(), [])
        r = self.run_sync("verify", "--version", self.version(), DBOPS_KUBE_PIN_REJECTED="1")
        self.assertEqual(r.returncode, 6, r.stderr)
        self.assertEqual(self.calls(), [])

    def test_missing_pin_touches_nothing(self):
        r = self.run_sync("publish", "--version", self.version(), pin=False)
        self.assertEqual(r.returncode, 6, r.stderr)
        self.assertEqual(self.calls(), [])

    def test_wrong_context_server_or_ca_refused_before_any_write(self):
        for env in ({"STUB_CONTEXT": "other"}, {"STUB_SERVER": "https://api.b"}, {"STUB_CA": base64.b64encode(b"x").decode()}):
            self.log.unlink(missing_ok=True)
            r = self.run_sync("publish", "--version", self.version(), **env)
            self.assertEqual(r.returncode, 6, (env, r.stderr))
            self.assertFalse([c for c in self.calls() if "apply" in c or "create" in c], env)

    def test_matching_pin_publishes_with_context_on_every_call(self):
        r = self.run_sync("publish", "--version", self.version())
        self.assertEqual(r.returncode, 0, r.stderr)
        mutating = [c for c in self.calls() if not c.startswith("config current-context")]
        self.assertTrue(mutating)
        self.assertTrue(all(c.startswith("--context ctx-a") for c in mutating), mutating)
        self.assertTrue(any(" apply " in " " + c + " " and "-n db-monitoring" in c for c in mutating))

    def test_publish_uses_private_copy_and_cleans_up(self):
        original = (self.agent / "config/daily-reporting.yaml").read_bytes()
        result = self.run_sync("publish", "--version", self.version())
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot_path = Path(self.log.with_name(self.log.name + ".source").read_text().strip())
        self.assertNotEqual(snapshot_path, self.agent / "config/daily-reporting.yaml")
        self.assertEqual(self.log.with_name(self.log.name + ".snapshot").read_bytes(), original)
        self.assertFalse(snapshot_path.exists(), "snapshot must be removed after publication")

    def test_pin_failure_after_apply_exits_7_state_unknown(self):
        r = self.run_sync("publish", "--version", self.version(), STUB_FLIP_AFTER_APPLY="1")
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertTrue(any(" apply " in " " + c + " " for c in self.calls()))

    def test_apply_failure_exits_7_state_unknown(self):
        r = self.run_sync("publish", "--version", self.version(), STUB_APPLY_FAIL="1")
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertTrue(any(" apply " in " " + c + " " for c in self.calls()))

    def test_apply_nonzero_7_also_exits_7_state_unknown(self):
        r = self.run_sync("publish", "--version", self.version(), STUB_EARLY_ABORT="1")
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertTrue(any(" apply " in " " + c + " " for c in self.calls()))

    def test_create_failure_never_exits_6(self):
        r = self.run_sync("publish", "--version", self.version(), STUB_CREATE_FAIL="1")
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertTrue(any(" create " in " " + c + " " for c in self.calls()))

    def test_verify_requires_exact_remote_configmap_bytes(self):
        for change in (lambda raw: raw + b" ", lambda raw: raw + b"\n",
                       lambda raw: raw.replace(b"\n", b"\r\n")):
            self.log.unlink(missing_ok=True)
            self.assertEqual(self.run_sync("verify", "--version", self.version()).returncode, 0)
            expected = (self.agent / "config/daily-reporting.yaml").read_bytes()
            remote = change(expected)
            self.assertNotEqual(remote, expected)
            r = self.run_sync("verify", "--version", self.version(), STUB_REPORTING_B64=base64.b64encode(remote).decode())
            self.assertEqual(r.returncode, 5, r.stderr)
            self.assertTrue(any(" get configmap " in " " + c + " " for c in self.calls()))
        self.assertFalse(self.canary.exists())

    def test_stale_version_refused_without_kubectl(self):
        r = self.run_sync("publish", "--version", "console-" + "0" * 32)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
