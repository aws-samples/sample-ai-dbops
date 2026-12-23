"""로컬 기동 테스트(수동 실행): 번들 → init-user → serve 가 실제로 listening 되는지.

    python3 deploy-patch/tests/manual_startup_check.py

프로세스를 띄우므로 자동 테스트 묶음(unittest)에는 넣지 않는다. 루프백 바인드이므로
TLS 자료 없이 띄우고(서버 guard 상 허용), 첫 줄 listening JSON 을 확인한 뒤 종료한다.
AWS/DB 호출은 없다(기동만 확인하며 진단 질의는 하지 않는다).
"""
import json, os, subprocess, sys, tempfile, time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
import support  # noqa
from dbops_management import bundle as bundle_module, render

FAKE_INIT_PW = "LocalStartupTest-14plus!"


def _checked_argv(argv):
    """Child argv built in this script (never a shell string)."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a non-empty list of str")
    return argv


cfg = support.config()
work = Path(tempfile.mkdtemp(prefix="console-start-"))
bundle = bundle_module.collect(support.SOURCE, support.EDITION, require_diagnosis=True)
repo = bundle_module.materialize(bundle, work)
state = work / "state"; private = state / "private"; private.mkdir(parents=True)
(state / "diagnosis.json").write_text(render.diagnosis_json(cfg), encoding="utf-8")
print("bundle files:", len(bundle.entries), "repo:", repo)

console = repo / "central-console" / "console.py"
env = dict(os.environ, DBOPS_CONSOLE_INIT_PASSWORD=FAKE_INIT_PW)
init_call = [_checked_argv([sys.executable, str(console), "init-user", "--username", "admin", "--role", "admin",
                        "--repo", str(repo), "--state-dir", str(private),
                        "--password-env", "DBOPS_CONSOLE_INIT_PASSWORD"])]
init = subprocess.run(*init_call, capture_output=True, text=True, env=env)
print("init-user rc", init.returncode, init.stdout.strip()[:200], init.stderr.strip()[:300])
if init.returncode != 0:
    sys.exit(1)

sys.path.insert(0, str(TESTS.parent / "image"))
import bootstrap
argv = bootstrap.serve_argv({"DBOPS_MANUAL_AI_ENABLED": "true"}, repo, private, state, "", "")
# 로컬 기동 테스트는 루프백 바인드이므로 TLS 자료 없이 띄운다(서버 guard 상 허용)
argv = [a for a in argv if a not in ("--tls-cert", "--tls-key", "")]
argv[argv.index("--host") + 1] = "127.0.0.1"
argv[argv.index("--origin") + 1] = "http://127.0.0.1:8781"
argv[argv.index("--port") + 1] = "8781"
print("serve argv:", " ".join(a for a in argv if "--" in a or a.endswith("json")))
serve_call = [_checked_argv(argv)]
proc = subprocess.Popen(*serve_call, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
first = ""
deadline = time.time() + 25
while time.time() < deadline:
    if proc.poll() is not None:
        break
    line = proc.stdout.readline()
    if line.strip():
        first = line.strip(); break
    time.sleep(0.2)
if not first and proc.poll() is not None:
    print("STARTUP FAILED rc", proc.returncode)
    print("stdout:", (proc.stdout.read() or "")[:800])
    print("stderr:", (proc.stderr.read() or "")[:1200])
    sys.exit(2)
print("first line:", first)
proc.terminate()
try:
    proc.wait(timeout=10)
except Exception:
    proc.kill()
print("WORK:", work)
