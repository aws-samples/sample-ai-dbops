"""
server.py / agent_api.py 를 밖에서 불러 쓰는 쪽이 깨지지 않는지 확인하는 오프라인 시험.

중앙 콘솔(central-console/dbops_console/peer_incidents.py)은 ai-agent/console/server.py 를 파일 경로로 실행한다.
그때 미리 올려 두는 모듈은 agent_api, tool_view, web_auth, module_gateway 넷뿐이고 ai-agent/console 은 sys.path 에 없다.
따라서 server.py 에 `import appsignals_routes` 같은 모듈 수준 import 가 하나라도 생기면 그 연결 전체가 죽는다.
Application Signals 모듈 3개는 main() 안에서 경로로만 불러온다.

  (a) 중앙 콘솔의 PeerIncidents._load_module() 이 지금의 server.py 를 그대로 올린다 (별도 프로세스)
  (b) server.py · agent_api.py 의 모듈 수준 import 가 기준 커밋(7be0d31)과 같다 (AST 비교)
  (c) 두 파일을 import 할 때 여는 파일이 기준 커밋보다 늘지 않았다 (builtins.open 기록 비교, 별도 프로세스)
  (d) 전역 3개가 None 이면 /api/appsignals/* 는 없는 경로와 똑같이 답한다
  (e) main() 은 모듈 3개를 경로로 올리기만 한다 (AWS 호출·파일 열기 없음). 실패해도 콘솔은 시작한다

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_appsignals_peer_load.py
"""

import ast
import functools
import http.client
import ipaddress
import json
import os
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parents[1]
BASE = "7be0d31"
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import server  # noqa: E402
import test_web_mode as wm  # noqa: E402  (가짜 Backend)

NEW_MODULES = ("appsignals_api.py", "appsignals_routes.py")
SIBLING_NAMES = {"server", "agent_api", "tool_view", "web_auth", "module_gateway", "lab", "appsignals_api",
                 "appsignals_routes"}


def _clean_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") and k != "PYTHONPATH"}
    env.update(AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true")
    return env


def _git_show(path: str) -> str:
    done = subprocess.run(["git", "-C", str(REPO), "show", f"{BASE}:{path}"], capture_output=True, text=True)
    if done.returncode != 0:
        pytest.skip(f"기준 커밋 {BASE} 을 읽을 수 없다 (git 저장소 밖에서 실행)")
    return done.stdout


# ───────────────────────────── (a) 중앙 콘솔의 로더 ─────────────────────────────

_PEER_LOAD = r"""
import json, sys
from pathlib import Path
repo = Path(sys.argv[1])
sys.path.insert(0, str(repo / "central-console"))
from dbops_console.peer_incidents import PeerIncidents, SIBLINGS
console = (repo / "ai-agent" / "console").resolve()
before = set(sys.modules)
peer = PeerIncidents(repo, enable_live=True, backend_factory=lambda module: object())
module = peer._load_module()
loaded = set(sys.modules) - before
print(json.dumps({
    "siblings": list(SIBLINGS),
    "console_on_path": any(p and Path(p).resolve() == console for p in sys.path),
    "file": str(Path(module.__file__).resolve()),
    "globals": [module.APPSIG, module.APPROUTES],
    "has_start_app": hasattr(module.Backend, "start_app"),
    "new_loaded": sorted(m for m in loaded if m.split(".")[0] in
                         {"appsignals_api", "appsignals_routes", "lab"}),
    "sibling_loaded": sorted(m for m in loaded if m in SIBLINGS),
}))
"""

ALL_INTERFACES = str(ipaddress.IPv4Address(0))    # "0.0.0.0": --bind 인자 값 (시험은 소켓을 열지 않는다)


def _run(argv, **kwargs):
    """Run a test-built command given as a list argv (never a shell string)."""
    if not isinstance(argv, (list, tuple)) or kwargs.get("shell"):
        raise TypeError("argv must be a list/tuple and shell=True is refused")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def test_central_peer_loader_still_loads_server_by_path(tmp_path):
    if not (REPO / "central-console" / "dbops_console" / "peer_incidents.py").is_file():
        pytest.skip("central-console 이 없는 배포")
    script = tmp_path / "peer_load.py"
    script.write_text(_PEER_LOAD)
    done = _run([sys.executable, str(script), str(REPO)], capture_output=True, text=True, env=_clean_env(),
                cwd=tmp_path, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    # 중앙 콘솔이 미리 올리는 모듈은 여전히 넷뿐이고, ai-agent/console 은 sys.path 에 없다
    assert out["siblings"] == ["agent_api", "tool_view", "web_auth", "module_gateway"]
    assert out["console_on_path"] is False and out["sibling_loaded"] == sorted(out["siblings"])
    assert out["file"] == str((CONSOLE / "server.py").resolve())
    # main() 이 돌지 않았으므로 전역은 None, 새 모듈은 하나도 올라오지 않았다
    assert out["globals"] == [None, None] and out["new_loaded"] == []
    assert out["has_start_app"] is True


# ───────────────────────────── (b) 모듈 수준 import ─────────────────────────────

def _module_level_imports(source: str) -> list[str]:
    """함수·클래스 밖의 import 문 (if/try/with 안쪽 포함)."""
    found = []

    def visit(nodes):
        for node in nodes:
            if isinstance(node, ast.Import):
                found.extend(f"import {a.name} as {a.asname}" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                found.extend(f"from {'.' * node.level}{node.module or ''} import {a.name} as {a.asname}" for a in node.names)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            else:
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(node, field, []) or [])
                for handler in getattr(node, "handlers", []) or []:
                    visit(handler.body)
    visit(ast.parse(source).body)
    return sorted(found)


@pytest.mark.parametrize("name", ["server.py", "agent_api.py"])
def test_no_new_module_level_import(name):
    old = _module_level_imports(_git_show(f"ai-agent/console/{name}"))
    new = _module_level_imports((CONSOLE / name).read_text(encoding="utf-8"))
    assert new == old
    assert not any(part in line for line in new for part in ("appsignals",))


def test_import_scanner_sees_nested_and_ignores_function_level():
    source = "import a\ntry:\n    import b\nexcept ImportError:\n    from c import d\nif x:\n    import e\n" \
             "def f():\n    import g\nclass K:\n    import h\n"
    assert _module_level_imports(source) == ["from c import d as None", "import a as None", "import b as None",
                                             "import e as None"]


@pytest.mark.parametrize("relpath", NEW_MODULES)
def test_new_modules_import_only_stdlib_and_boto(relpath):
    """새 모듈은 같은 폴더의 다른 모듈을 이름으로 import 하지 않는다 (함수 안쪽 import 포함)."""
    tree = ast.parse((CONSOLE / relpath).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "상대 import 없음"
            names.add((node.module or "").split(".")[0])
    assert not names & SIBLING_NAMES
    assert names <= set(sys.stdlib_module_names) | {"boto3", "botocore"}, names


# ───────────────────────────── (c) import 때 여는 파일 ─────────────────────────────

_RECORD_OPENS = r"""
import builtins, io, json, os, sys
console = os.path.realpath(sys.argv[1])
root = os.path.dirname(console)
opened = []
real_open = builtins.open

def recording(file, *args, **kwargs):
    if isinstance(file, (str, bytes, os.PathLike)):
        opened.append(os.path.realpath(os.fsdecode(file)))
    return real_open(file, *args, **kwargs)

builtins.open = recording
io.open = recording          # pathlib 의 read_text / open 은 io.open 을 부른다
sys.path.insert(0, console)
import agent_api
import server
builtins.open = real_open
io.open = real_open
print(json.dumps(sorted({p.replace(root, "<ai-agent>") for p in opened})))
"""
_BASE_FILES = ("console/server.py", "console/agent_api.py", "console/tool_view.py", "console/web_auth.py",
               "console/module_gateway.py", "workflow/src/cognito_jwt.py")


def _recorded_opens(script: Path, console: Path) -> list[str]:
    done = _run([sys.executable, str(script), str(console)], capture_output=True, text=True,
                env=_clean_env(), cwd=script.parent, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_importing_opens_no_file_the_base_commit_does_not_open(tmp_path):
    base = tmp_path / "base" / "ai-agent"
    for relpath in _BASE_FILES:
        target = base / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_git_show(f"ai-agent/{relpath}"), encoding="utf-8")
    script = tmp_path / "record_opens.py"
    script.write_text(_RECORD_OPENS)
    old = _recorded_opens(script, base / "console")
    new = _recorded_opens(script, CONSOLE)
    assert set(new) <= set(old), sorted(set(new) - set(old))
    # 기록기가 실제로 동작했는지: 두 쪽 모두 승인 검증 모듈을 경로로 읽지는 않지만(import 기계가 읽음) 무언가는 열었거나 둘 다 비어 있다
    assert not any("appsignals" in p or "app_services" in p or "application" in p for p in new)


def test_open_recorder_catches_pathlib_and_builtin_open(tmp_path):
    """(c) 의 기록기가 Path.read_text 와 open() 을 모두 잡는지 확인한다 (못 잡으면 위 시험은 항상 통과한다)."""
    console = tmp_path / "fake" / "console"
    console.mkdir(parents=True)
    (console / "data.json").write_text("{}")
    (console / "other.txt").write_text("x")
    (console / "agent_api.py").write_text(
        "from pathlib import Path\nVALUE = (Path(__file__).parent / 'data.json').read_text()\n")
    (console / "server.py").write_text(
        "import os\nwith open(os.path.join(os.path.dirname(__file__), 'other.txt')) as f:\n    VALUE = f.read()\n")
    script = tmp_path / "record_opens.py"
    script.write_text(_RECORD_OPENS)
    assert _recorded_opens(script, console) == ["<ai-agent>/console/data.json", "<ai-agent>/console/other.txt"]


# ───────────────────────────── (d) 전역이 None 일 때 ─────────────────────────────

def _serve(monkeypatch, be):
    monkeypatch.setattr(server, "WEB", None)
    monkeypatch.setattr(server, "BE", be)
    monkeypatch.setattr(server, "MODULES", None)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    srv.daemon_threads = True
    threading.Thread(target=lambda: srv.serve_forever(poll_interval=0.02), daemon=True).start()
    return srv


def _call(port, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": f"127.0.0.1:{port}", "X-Console-Token": server.TOKEN}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    response = conn.getresponse()
    payload = response.read()
    headers = {k: v for k, v in response.getheaders() if k.lower() not in ("date",)}
    conn.close()
    return response.status, headers, payload


def test_module_globals_start_as_none():
    source = (CONSOLE / "server.py").read_text(encoding="utf-8")
    for name in ("APPSIG", "APPROUTES"):
        assert f"\n{name} = None" in source


@pytest.mark.parametrize("be", [None, "fake"])
def test_without_main_appsignals_paths_answer_like_unknown_paths(monkeypatch, be):
    """중앙 콘솔이 올린 모듈과 같은 상태(전역 None): 새 경로는 이전의 '없는 경로'와 바이트까지 같은 응답이다."""
    for name in ("APPSIG", "APPROUTES"):
        monkeypatch.setattr(server, name, None)
    srv = _serve(monkeypatch, wm.FakeBackend() if be else None)
    port = srv.server_address[1]
    try:
        for path in ("/api/appsignals/overview", "/api/appsignals/scenarios", "/api/appsignals/services/order-api/health"):
            assert _call(port, "GET", path) == _call(port, "GET", "/api/no-such-path")
        for path in ("/api/appsignals/scenarios/start", "/api/appsignals/investigate"):
            assert _call(port, "POST", path, {"service": "order-api"}) == \
                _call(port, "POST", "/api/no-such-path", {"service": "order-api"})
        status, _, payload = _call(port, "GET", "/api/appsignals/overview")
        if be:
            assert (status, json.loads(payload)) == (404, {"error": "not found"})
        else:
            assert status == 503 and json.loads(payload)["code"] == "agent_unavailable"
        # 설정 응답: 화면은 꺼진 것으로 본다
        config = json.loads(_call(port, "GET", "/api/config")[2])
        assert config["appsignals"] == {"configured": False} and "app_scenarios_enabled" not in config
    finally:
        srv.shutdown()
        srv.server_close()


def test_config_keeps_every_existing_key(monkeypatch):
    for name in ("APPSIG", "APPROUTES"):
        monkeypatch.setattr(server, name, None)
    srv = _serve(monkeypatch, wm.FakeBackend())
    try:
        config = json.loads(_call(srv.server_address[1], "GET", "/api/config")[2])
    finally:
        srv.shutdown()
        srv.server_close()
    assert set(config) == {"mode", "region", "account", "caller", "can_approve", "state_machine", "appsignals"}
    assert config["mode"] == "local" and "lab_enabled" not in config and config["can_approve"] is True


# ───────────────────────────── (e) main() 의 연결 ─────────────────────────────

class _NoAwsSession:
    """main() 이 Application Signals 모듈을 올리는 동안 AWS 클라이언트를 만들면 실패한다."""

    region_name = "us-east-1"

    def __init__(self, allowed=()):
        self.allowed, self.created = set(allowed), []

    def client(self, name, **kwargs):
        self.created.append(name)
        if name not in self.allowed:
            raise AssertionError(f"unexpected boto3 client {name}")
        return Mock()


class _FakeServer:
    daemon_threads = False

    def __init__(self, address, handler):
        self.server_address = address

    def serve_forever(self):
        return None


def _run_main(monkeypatch, argv, env, session=None, web_cfg=None):
    for name in ("APPSIG", "APPROUTES", "BE", "WEB", "MODULES", "AGENT_ERROR", "APP_SERVICES_STATE"):
        monkeypatch.setattr(server, name, None)
    for key in ("DBOPS_EKS_CLUSTER", "AWS_PROFILE", "WEB_CONFIG_PARAM"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    session = session or _NoAwsSession()
    monkeypatch.setattr(server, "SESSION", session)
    monkeypatch.setattr(server, "Backend", wm.FakeBackend)
    monkeypatch.setattr(server, "ThreadingHTTPServer", _FakeServer)
    if web_cfg is not None:
        monkeypatch.setattr(server.web_auth, "load_config", lambda ssm, param: web_cfg)
        monkeypatch.setattr(server.web_auth, "WebAuth", lambda cfg, region: Mock(public_host="console.example.com"))
    monkeypatch.setattr(sys, "argv", ["server.py", *argv])
    server.main()
    return session


def test_main_local_without_cluster_loads_screen_in_empty_state(monkeypatch):
    session = _run_main(monkeypatch, ["--port", "0"], {})
    assert server.APPROUTES is not None and server.APPSIG is not None
    assert server.APPSIG.cluster == "" and server.APPSIG.account_id == ""
    assert Path(server.APPROUTES.__file__).resolve() == CONSOLE / "appsignals_routes.py"
    assert server.APPSIG.services_path == CONSOLE.parent / "workflow" / "app_services.json"
    assert session.created == []                    # 시작할 때 AWS 를 부르지 않는다
    # 이름으로 import 하지 않았다 → sys.modules 에도 없다
    assert not {"appsignals_api", "appsignals_routes"} & set(sys.modules)


def test_main_local_reads_the_cluster_from_the_environment(monkeypatch):
    session = _run_main(monkeypatch, ["--port", "0"], {"DBOPS_EKS_CLUSTER": "example-eks"})
    assert server.APPSIG.cluster == "example-eks" and session.created == []


def test_main_web_reads_cluster_and_account_from_web_config(monkeypatch):
    cfg = {"eks_cluster_name": "example-eks", "account_id": "111122223333"}
    session = _run_main(monkeypatch, ["--web", "--bind", ALL_INTERFACES, "--port", "0"],
                        {"WEB_CONFIG_PARAM": "/example/web-config", "DBOPS_EKS_CLUSTER": "ignored-in-web-mode"},
                        session=_NoAwsSession(allowed={"ssm"}), web_cfg=cfg)
    assert (server.APPSIG.cluster, server.APPSIG.account_id) == ("example-eks", "111122223333")
    assert session.created == ["ssm"]
    # AI 전용 템플릿: 계정 ID 키가 없다
    _run_main(monkeypatch, ["--web", "--bind", ALL_INTERFACES, "--port", "0"], {"WEB_CONFIG_PARAM": "/example/web-config"},
              session=_NoAwsSession(allowed={"ssm"}), web_cfg={"eks_cluster_name": "example-eks"})
    assert server.APPSIG.cluster == "example-eks" and server.APPSIG.account_id == ""
    # 클러스터 이름이 없는 설정 (이전 릴리스의 SSM 값)
    _run_main(monkeypatch, ["--web", "--bind", ALL_INTERFACES, "--port", "0"], {"WEB_CONFIG_PARAM": "/example/web-config"},
              session=_NoAwsSession(allowed={"ssm"}), web_cfg={"app_scenarios_enabled": True})
    assert server.APPSIG.cluster == "" and server.APPROUTES is not None


def test_main_survives_a_failed_load(monkeypatch, capsys):
    def broken(name, relpath):
        raise ImportError(f"cannot load {relpath} from /opt/dbops/secret-path")
    monkeypatch.setattr(server, "_load_sibling", broken)
    _run_main(monkeypatch, ["--port", "0"], {"DBOPS_EKS_CLUSTER": "example-eks"})
    assert (server.APPSIG, server.APPROUTES) == (None, None)
    assert isinstance(server.BE, wm.FakeBackend)        # 콘솔의 나머지는 평소대로 시작했다
    logged = capsys.readouterr().out
    assert "Application Signals screen unavailable (ImportError)" in logged and "secret-path" not in logged


def test_load_sibling_loads_by_path_without_registering():
    module = server._load_sibling("appsignals_routes", "appsignals_routes.py")
    assert Path(module.__file__).resolve() == CONSOLE / "appsignals_routes.py"
    assert callable(module.handle_get) and callable(module.handle_post)
    assert "appsignals_routes" not in sys.modules
