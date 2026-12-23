"""
server.py 와 aideploy 의 연결(넣은 네 군데, aideploy/entry.py) 오프라인 시험. AWS 호출 없음.

  (a) 실제 ThreadingHTTPServer 로: /api/ai-deploy/* 는 AI 연결(server.BE)이 없어도 답한다. server.AIDEPLOY 가 None 이면
      (기존 AI 콘솔, 이 파일을 경로로 불러 쓰는 중앙 콘솔) 없는 경로와 바이트까지 같은 응답이다
  (b) 소켓을 직접 열어: 거부한 POST 의 본문이 keep-alive 연결에 남지 않고, 본문을 읽지 못한 POST 는 연결을 닫는다
  (c) main(): --modules-config 가 있을 때만 켠다. 배포 기록이 없으면 AWS 클라이언트를 만들지 않고 안내 문장을 붙인다.
      기록된 접두사가 콘솔의 것과 다르면 전역·환경 변수에 적용하고 AI 연결을 한 번 다시 만든다. --skip-agent 면 아무것도 바꾸지 않는다.
      불러오기에 실패하면 예외 종류만 찍고 콘솔의 나머지는 그대로 시작한다

server 모듈은 다른 시험 파일과 함께 쓴다. 모든 시험은 monkeypatch 로만 바꾸고, 끝난 뒤 전역·환경 변수·sys.path·스레드가
원래대로인지 autouse fixture 가 확인한다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_aideploy_server.py
"""

import ast
import http.client
import ipaddress
import json
import os
import socket
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_aideploy"))

import server  # noqa: E402
import web_auth  # noqa: E402
import app_kit as kit  # noqa: E402
from aideploy import link as link_mod  # noqa: E402

JOB = "20261118T031502Z-4d5e6f"
SHARED = ("BE", "AGENT_ERROR", "INFRA_PREFIX", "AIDEPLOY", "MODULES", "WEB", "SESSION", "Backend",
          "ThreadingHTTPServer", "APPSIG", "APPROUTES")
ALL_INTERFACES = str(ipaddress.IPv4Address(0))    # "0.0.0.0": --bind 인자 값 (시험은 소켓을 열지 않는다)
GET_PATHS = ("/api/ai-deploy/status", "/api/ai-deploy/jobs", "/api/ai-deploy/plan", f"/api/ai-deploy/jobs/{JOB}/log")
POST_PATHS = ("/api/ai-deploy/deploy", "/api/ai-deploy/draft", f"/api/ai-deploy/jobs/{JOB}/cancel")


@pytest.fixture(autouse=True)
def shared_server_module_is_left_as_it_was():
    """다른 시험 파일과 같은 server 모듈을 쓴다: 전역, 환경 변수, sys.path, 스레드가 시험 전과 같아야 한다."""
    before = ({name: getattr(server, name) for name in SHARED}, os.environ.get("INFRA_PREFIX"), list(sys.path), sys.argv)
    threads = set(threading.enumerate())
    yield
    after = ({name: getattr(server, name) for name in SHARED}, os.environ.get("INFRA_PREFIX"), list(sys.path), sys.argv)
    assert after == before
    deadline = time.monotonic() + 5
    while set(threading.enumerate()) - threads and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not set(threading.enumerate()) - threads


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """실제 HTTP 서버(127.0.0.1 임의 포트). → start(aideploy=App|None, be=..., web=..., modules=...) → 포트"""
    servers = []

    def start(aideploy, *, be=None, web=None, modules=None):
        monkeypatch.setattr(server, "AIDEPLOY", aideploy)
        monkeypatch.setattr(server, "BE", be)
        monkeypatch.setattr(server, "WEB", web)
        monkeypatch.setattr(server, "MODULES", modules)
        monkeypatch.setattr(server, "AGENT_ERROR", None if be else link_mod.FAILED + link_mod.HINT)
        for name in ("APPSIG", "APPROUTES"):
            monkeypatch.setattr(server, name, None)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        srv.daemon_threads = True
        thread = threading.Thread(target=lambda: srv.serve_forever(poll_interval=0.02), daemon=True)
        thread.start()
        servers.append((srv, thread))
        return srv.server_address[1]

    yield start
    for srv, thread in servers:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


@pytest.fixture
def make(tmp_path, monkeypatch):
    made = []

    def build(**options):
        made.append(1)
        return kit.Kit(tmp_path / f"console{len(made)}", monkeypatch, **options)
    return build


def call(port, method, path, body=None, *, host=None, headers=None, raw=None):
    """→ (HTTP 코드, Date 를 뺀 응답 헤더, 본문 바이트)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    send = {"Host": host or f"127.0.0.1:{port}"}
    if host is None:
        send["X-Console-Token"] = server.TOKEN
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
    if data is not None:
        send["Content-Type"] = "application/json"
    send.update(headers or {})
    try:
        conn.request(method, path, body=data, headers=send)
        response = conn.getresponse()
        payload = response.read()
        return response.status, {k: v for k, v in response.getheaders() if k.lower() != "date"}, payload
    finally:
        conn.close()


def call_json(port, method, path, body=None, **options):
    status, _, payload = call(port, method, path, body, **options)
    return status, json.loads(payload)


def request_bytes(port, method, path, body: bytes = b"", content_type="application/json", extra=""):
    head = (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Console-Token: {server.TOKEN}\r\n"
            f"Content-Length: {len(body)}\r\n" + (f"Content-Type: {content_type}\r\n" if body else "") + extra + "\r\n")
    return head.encode() + body


def read_response(stream):
    """소켓에서 응답 하나를 읽는다. → (HTTP 코드, 본문 JSON) 또는 연결이 닫혔으면 None."""
    line = stream.readline()
    if not line:
        return None
    status = int(line.split()[1])
    length = 0
    while True:
        header = stream.readline()
        if header in (b"\r\n", b"\n", b""):
            break
        name, _, value = header.decode("latin-1").partition(":")
        if name.lower() == "content-length":
            length = int(value)
    return status, json.loads(stream.read(length))


# ───────────────────────────── (a) server.py 에 넣은 경로 ─────────────────────────────

def test_server__routes_answer_while_the_backend_is_missing(make, serve):
    k = make()
    port = serve(k.app, be=None, modules=k.modules)
    status, headers, payload = call(port, "GET", "/api/ai-deploy/status")
    body = json.loads(payload)
    assert status == 200 and body["enabled"] is True and body["state"] == "not_deployed" and body["can_deploy"] is True
    assert body["connection"]["ready"] is False
    assert headers["Content-Type"] == "application/json; charset=utf-8" and "default-src 'self'" in headers["Content-Security-Policy"]
    assert call_json(port, "GET", "/api/ai-deploy/jobs") == (200, {"jobs": []})
    status, body = call_json(port, "POST", "/api/ai-deploy/draft", {"draft": kit.DRAFT})
    assert status == 200 and body["errors"] == [] and (k.state_dir / "draft.json").is_file()
    status, body = call_json(port, "GET", "/api/ai-deploy/plan")
    assert status == 200 and len(body["digest"]) == 64
    status, body = call_json(port, "POST", "/api/ai-deploy/deploy", {"confirm": kit.ENV, "digest": body["digest"]})
    assert status == 202 and body["job_id"] == JOB
    assert call_json(port, "GET", "/api/ai-deploy/status")[1]["state"] == "deploying"
    # 다른 AI 경로는 지금처럼 503 이고, 안내 문장이 이 화면을 가리킨다
    for method, path in (("GET", "/api/fleet"), ("GET", "/api/incidents"), ("POST", "/api/triage")):
        status, body = call_json(port, method, path, {} if method == "POST" else None)
        assert status == 503 and body["code"] == "agent_unavailable" and "AI 스택 배포" in body["error"]
    # 인증은 server.Handler._guard 가 먼저 한다: 토큰이 없으면 이 패키지에 닿지 않는다
    status, body = call_json(port, "GET", "/api/ai-deploy/status", headers={"X-Console-Token": "wrong"})
    assert (status, body) == (401, {"error": "unauthorized"})
    assert call_json(port, "GET", "/api/ai-deploy/status", headers={"Host": "evil.example.com"})[0] == 403


@pytest.mark.parametrize("connected", [False, True])
def test_server__with_aideploy_none_the_paths_answer_byte_for_byte_like_an_unknown_path(make, serve, connected):
    """기존 AI 콘솔과, server.py 를 경로로 불러 쓰는 중앙 콘솔: 전역이 None 이라 경로가 없는 것과 같다."""
    k = make(connected=connected)
    port = serve(None, be=k.state["BE"], modules=None)
    for path in GET_PATHS:
        assert call(port, "GET", path) == call(port, "GET", "/api/no-such-path"), path
    body = {"confirm": kit.ENV, "digest": "0" * 64}
    for path in POST_PATHS:
        assert call(port, "POST", path, body) == call(port, "POST", "/api/no-such-path", body), path
    status, payload = call_json(port, "GET", "/api/ai-deploy/status")
    if connected:
        assert (status, payload) == (404, {"error": "not found"})
    else:
        assert status == 503 and payload["code"] == "agent_unavailable"
    assert k.store.calls == [] and k.cfn.calls == [] and not k.state_dir.exists()


def test_server__config_keeps_its_keys_and_reports_the_agent_error_with_the_hint(make, serve):
    k = make()
    k.link.add_hint()
    port = serve(k.app, be=None, modules=k.modules)
    monkey_error = k.state["AGENT_ERROR"]
    server.AGENT_ERROR = monkey_error                   # serve() 가 monkeypatch 로 잡아 둔 전역이다 (시험 뒤에 되돌아간다)
    status, config = call_json(port, "GET", "/api/config")
    assert status == 200 and set(config) == {"mode", "region", "account", "caller", "can_approve", "state_machine",
                                             "appsignals", "modules"}
    assert config["modules"]["agent"] == {"enabled": True, "ready": False, "deploymentPending": True,
                                          "error": link_mod.FAILED + link_mod.HINT}
    assert k.store.calls == [] and k.cfn.calls == [] and not k.state_dir.exists()


@pytest.mark.parametrize("phase,running,expected", [("deploying", False, False), ("deploying", True, True),
                                                            ("removed", False, True), ("deployed", False, False),
                                                            ("failed", False, False), ("removing", False, False)])
def test_server__config_distinguishes_deployment_pending_from_connection_failure(make, serve, phase, running, expected):
    k = make(jobs=True)
    record = k.deployed()
    k.store._write("deployment.json", {**record, "phase": phase})
    k.app._caller = kit.ACCOUNT
    k.jobs.current = JOB if running else None
    port = serve(k.app, be=None, modules=k.modules)
    status, config = call_json(port, "GET", "/api/config")
    assert status == 200 and config["modules"]["agent"]["deploymentPending"] is expected
    assert k.store.calls == [] and k.cfn.calls == [] and k.discovery.calls == []


def test_server__config_uses_the_local_lock_when_a_job_is_unattached(make, serve):
    k = make()
    record = k.deployed()
    k.store._write("deployment.json", {**record, "phase": "deploying"})
    k.app._caller = kit.ACCOUNT
    k.jobs.lock = True
    port = serve(k.app, be=None, modules=k.modules)
    assert call_json(port, "GET", "/api/config")[1]["modules"]["agent"]["deploymentPending"] is True
    assert k.store.calls == [] and k.cfn.calls == [] and k.discovery.calls == []


def test_server__config_never_marks_foreign_or_unverified_record_as_pending(make, serve):
    k = make(jobs=True)
    record = k.deployed()
    k.store._write("deployment.json", {**record, "phase": "deploying"})
    k.jobs.current = JOB
    port = serve(k.app, be=None, modules=k.modules)
    assert call_json(port, "GET", "/api/config")[1]["modules"]["agent"]["deploymentPending"] is False
    k.app._caller = kit.ACCOUNT
    for change in ({"env_name": "other"}, {"region": "us-east-1"}, {"account_id": "000000000000"}):
        k.store._write("deployment.json", {**record, "phase": "deploying", **change})
        assert call_json(port, "GET", "/api/config")[1]["modules"]["agent"]["deploymentPending"] is False
    assert k.cfn.calls == [] and k.discovery.calls == []


@pytest.mark.parametrize("phase", [None, "removed", "deploying", "deployed"])
def test_server__config_never_waits_for_deployment_when_the_agent_is_explicitly_skipped(make, serve, phase):
    k = make(skip_agent=True, jobs=True)
    if phase is not None:
        record = k.deployed()
        k.store._write("deployment.json", {**record, "phase": phase})
        k.app._caller = kit.ACCOUNT
        k.jobs.current = JOB if phase == "deploying" else None
    port = serve(k.app, be=None, modules=k.modules)
    error = "--skip-agent 없이 다시 시작하세요."
    server.AGENT_ERROR = error
    status, config = call_json(port, "GET", "/api/config")
    assert status == 200 and config["modules"]["agent"] == {
        "enabled": True, "ready": False, "deploymentPending": False, "error": error}
    assert k.store.calls == [] and k.cfn.calls == [] and k.discovery.calls == []
    assert k.link.reloads == [] and k.backend_class.made == 0


def test_server__the_account_id_does_not_cross_the_wire(make, serve):
    k = make(connected=True, jobs=True)
    k.deployed()
    k.jobs.records.append({"id": JOB, "kind": "ai-deploy", "title": "AI 스택 배포", "status": "failed", "step": None,
                           "started": None, "ended": None, "exit_code": 1, "meta": {"by": kit.CALLER, "request_id": kit.TOKEN}})
    k.store.write_result(kit.result_for(kit.TOKEN, status="failed"))
    port = serve(k.app, be=k.state["BE"], modules=k.modules)
    for path in ("/api/ai-deploy/status", "/api/ai-deploy/jobs", f"/api/ai-deploy/jobs/{JOB}", "/api/ai-deploy/plan",
                 "/api/ai-deploy/removal-plan", "/api/ai-deploy/inventory", "/api/ai-deploy/draft"):
        status, _, payload = call(port, "GET", path)
        assert status == 200 and not kit.leaks(payload.decode("utf-8")), path
    k.cfn.error = kit.aws_failure()                     # 오류 문장에 계정 ID 와 ARN 이 있다
    status, _, payload = call(port, "GET", "/api/ai-deploy/status")
    assert status == 502 and json.loads(payload) == {"error": "AWS 호출에 실패했습니다 (DescribeStacks: AccessDenied).", "code": "aws_error",
                                                     "detail": "DescribeStacks: AccessDenied"}
    k.cfn.error = RuntimeError(f"boom {kit.CALLER}")    # server.py 의 바깥 except(str(e)[:300]) 까지 가지 않는다
    status, _, payload = call(port, "GET", "/api/ai-deploy/status")
    assert status == 500 and json.loads(payload) == {"error": "요청을 처리하지 못했습니다.", "code": "internal"}
    status, _, payload = call(port, "POST", "/api/ai-deploy/reconnect", {})
    assert status == 500 and json.loads(payload)["code"] == "internal" and not kit.leaks(payload.decode("utf-8"))


def test_server__web_mode_session_origin_and_install_right_through_the_real_handler(make, serve):
    k = make(mode="web", jobs=True)
    k.deployed()
    port = serve(k.app, be=None, web=k.web, modules=k.modules)
    host = k.web.public_host
    installer = {"Cookie": f"{web_auth.SESSION_COOKIE}={'s' * 24}"}
    viewer = {"Cookie": f"{web_auth.SESSION_COOKIE}={'v' * 24}"}
    # 로그인하지 않았으면 _guard 가 401 로 답한다 (이 패키지에 닿지 않는다)
    assert call_json(port, "GET", "/api/ai-deploy/status", host=host) == (401, {"error": "login_required"})
    status, headers, payload = call(port, "GET", "/api/ai-deploy/status", host=host, headers=installer)
    body = json.loads(payload)
    assert status == 200 and body["mode"] == "web" and body["can_deploy"] is True and body["state"] == "deployed"
    assert headers["Strict-Transport-Security"] and not kit.leaks(payload.decode("utf-8"))
    status, body = call_json(port, "GET", "/api/ai-deploy/status", host=host, headers=viewer)
    assert status == 200 and body["can_deploy"] is False and "created_by" not in body["deployment"]
    for path in ("/api/ai-deploy/draft", "/api/ai-deploy/plan", "/api/ai-deploy/jobs", "/api/ai-deploy/inventory"):
        assert call_json(port, "GET", path, host=host, headers=viewer)[1]["code"] == "forbidden", path
    # 쿠키로 인증한 POST 는 Origin 이 있어야 한다. 다른 출처는 _guard 가 먼저 막는다
    assert call_json(port, "POST", "/api/ai-deploy/reconnect", {}, host=host, headers=installer) == (
        403, {"error": "같은 출처에서 보낸 요청만 받습니다 (Origin 헤더가 없습니다).", "code": "origin_required"})
    assert call_json(port, "POST", "/api/ai-deploy/reconnect", {}, host=host,
                     headers={**installer, "Origin": "https://evil.example.com"}) == (401, {"error": "unauthorized"})
    assert k.link.reloads == []
    status, body = call_json(port, "POST", "/api/ai-deploy/reconnect", {}, host=host, headers={**installer, "Origin": k.web.origin})
    assert status == 200 and body["connection"]["ready"] is True and k.link.reloads == [(kit.PREFIX, False)]
    status, body = call_json(port, "POST", "/api/ai-deploy/reconnect", {}, host=host, headers={**viewer, "Origin": k.web.origin})
    assert (status, body["code"]) == (403, "forbidden") and len(k.link.reloads) == 1
    assert None not in k.modules.asked                  # 웹 모드에서는 roles(None) 을 부르지 않는다


# ───────────────────────────── (b) 소켓: keep-alive 연결과 본문 ─────────────────────────────

def test_server__raw_socket_a_forbidden_post_with_a_body_does_not_poison_the_connection(make, serve):
    k = make()
    k.modules.roles = lambda claims=None: (False, "viewer")       # 설치 권한이 없는 사용자
    port = serve(k.app, be=None, modules=k.modules)
    body = json.dumps({"confirm": kit.ENV, "digest": "0" * 64, "padding": "GET /api/x HTTP/1.1\r\n\r\n" * 40}).encode()
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        stream = sock.makefile("rb")
        # 요청 셋을 한 번에 보낸다: 거부될 POST(본문 있음) → 없는 경로의 POST(본문 있음) → GET
        sock.sendall(request_bytes(port, "POST", "/api/ai-deploy/deploy", body)
                     + request_bytes(port, "POST", "/api/ai-deploy/no-such-route", body)
                     + request_bytes(port, "GET", "/api/ai-deploy/status"))
        assert read_response(stream) == (403, {"error": kit.FORBIDDEN,
                                               "code": "forbidden"})
        assert read_response(stream) == (404, {"error": "찾을 수 없습니다.", "code": "not_found"})
        status, payload = read_response(stream)
        assert status == 200 and payload["can_deploy"] is False and payload["state"] == "not_deployed"
        # 같은 연결로 한 번 더
        sock.sendall(request_bytes(port, "GET", "/api/ai-deploy/status"))
        assert read_response(stream)[0] == 200
        stream.close()
    assert k.store.calls == [] and k.jobs.records == []


@pytest.mark.parametrize("name, content_type, body, declared", [
    ("wrong content type", "text/plain", b'{"confirm": "example-env"}', None),
    ("form post", "application/x-www-form-urlencoded", b"confirm=example-env", None),
    ("too large", "application/json", b"{}", 20000),
    ("not json", "application/json", b"{confirm", None),
])
def test_server__raw_socket_a_post_whose_body_cannot_be_read_closes_the_connection(make, serve, name, content_type, body, declared):
    k = make()
    port = serve(k.app, be=None, modules=k.modules)
    first = request_bytes(port, "POST", "/api/ai-deploy/deploy", body, content_type)
    if declared:
        first = first.replace(f"Content-Length: {len(body)}".encode(), f"Content-Length: {declared}".encode())
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        stream = sock.makefile("rb")
        sock.sendall(first + request_bytes(port, "GET", "/api/ai-deploy/status"))
        assert read_response(stream) == (400, {"error": "요청 본문 형식이 올바르지 않습니다.", "code": "bad_request"})
        assert read_response(stream) is None            # 서버가 연결을 닫았다: 뒤따라 보낸 요청은 처리되지 않는다
        stream.close()
    assert k.store.calls == [] and k.jobs.records == [] and k.cfn.calls == []


# ───────────────────────────── (c) main() 과 entry.configure ─────────────────────────────

class _NoAwsSession:
    """AWS 클라이언트를 만들면 기록하고 실패한다."""

    region_name = "us-east-1"

    def __init__(self, allowed=()):
        self.allowed, self.created = set(allowed), []

    def client(self, name, **kwargs):
        self.created.append(name)
        if name not in self.allowed:
            raise AssertionError(f"unexpected boto3 client {name} for {kit.CALLER}")
        return Mock()


class _StsSession(_NoAwsSession):
    """STS 만 답하는 세션 (이 콘솔의 자격 증명이 속한 계정). 다른 클라이언트를 만들면 실패한다."""

    def __init__(self, account=kit.ACCOUNT):
        super().__init__(allowed=("sts",))
        self.account = account

    def client(self, name, **kwargs):
        super().client(name, **kwargs)
        return type("Sts", (), {"get_caller_identity": lambda _self: {"Account": self.account, "Arn": kit.CALLER}})()


class _FakeServer:
    daemon_threads = False

    def __init__(self, address, handler):
        self.server_address = address

    def serve_forever(self):
        return None


@pytest.fixture
def run_main(tmp_path, monkeypatch):
    """server.main() 을 가짜 Backend · 가짜 HTTP 서버로 한 번 돌린다. → run(argv, …) → (세션, Backend 클래스, 상태 디렉터리)"""
    root = tmp_path / "state"
    config = root / "gateway-0a1b" / "modules.json"
    config.parent.mkdir(parents=True)
    config.write_text("{}")

    def run(argv=("--modules-config",), *, fail=None, session=None, web_cfg=None, env=None, loader=None):
        for name in ("APPSIG", "APPROUTES", "BE", "WEB", "MODULES", "AGENT_ERROR", "AIDEPLOY", "APP_SERVICES_STATE"):
            monkeypatch.setattr(server, name, None)
        monkeypatch.setattr(server, "INFRA_PREFIX", kit.CONSOLE_PREFIX)
        monkeypatch.setenv("INFRA_PREFIX", kit.CONSOLE_PREFIX)
        monkeypatch.setattr(sys, "path", list(sys.path))
        for key in ("DBOPS_EKS_CLUSTER", "AWS_PROFILE", "WEB_CONFIG_PARAM", "DBOPS_AI_DEPLOY_STATE_DIR"):
            monkeypatch.delenv(key, raising=False)
        for key, value in (env or {}).items():
            monkeypatch.setenv(key, value)
        backend = type("Backend", (kit.FakeBackend,), {"made": 0, "fail": fail,
                                                       "__init__": lambda self: kit.FakeBackend.__init__(self, vars(server))})
        session = session or _NoAwsSession()
        monkeypatch.setattr(server, "SESSION", session)
        monkeypatch.setattr(server, "Backend", backend)
        monkeypatch.setattr(server, "ThreadingHTTPServer", _FakeServer)
        if web_cfg is not None:
            monkeypatch.setattr(server.web_auth, "load_config", lambda ssm, param: web_cfg)
            monkeypatch.setattr(server.web_auth, "WebAuth", lambda cfg, region: kit.FakeWeb())
        if loader is not None:
            monkeypatch.setattr(server, "_load_sibling", loader)
        argv = [str(config) if item == "--modules-config-path" else item for item in
                sum(([item, "--modules-config-path"] if item == "--modules-config" else [item] for item in argv), [])]
        monkeypatch.setattr(sys, "argv", ["server.py", "--port", "0", *argv])
        server.main()
        return session, backend, root / "ai-deploy"

    return run


def write_record(state_dir, **changes):
    """실제 Store 로 배포 기록을 쓴다 (이 프로세스의 환경 이름·리전으로)."""
    from aideploy import store
    record = {**kit.record_for(kit.all_stacks()), "env_name": server.ENV_NAME, "region": server.REGION, **changes}
    store.Store(state_dir).save_record(record)
    return record


def test_server__main_without_modules_config_leaves_the_feature_off(run_main):
    session, backend, state_dir = run_main(argv=())
    assert server.AIDEPLOY is None and isinstance(server.BE, kit.FakeBackend) and backend.made == 1
    assert server.AGENT_ERROR is None and server.INFRA_PREFIX == kit.CONSOLE_PREFIX
    assert session.created == [] and not state_dir.exists()


def test_server__main_points_the_service_list_at_the_state_directory(run_main, tmp_path):
    """통합 콘솔: 조사 대상 서비스 목록은 AI 스택 배포의 상태 디렉터리에 있는 파일을 먼저 읽는다 (서비스 조사를 켠 배포가
    적는다). 릴리스 폴더는 업데이트 때 바뀌지만 상태 디렉터리는 남는다. 콘솔을 다시 시작하지 않아도 바뀐다."""
    from aideploy import store
    session, _, state_dir = run_main()
    listed = state_dir / "app_services.json"
    release = CONSOLE.parent / "workflow" / "app_services.json"
    assert server.APP_SERVICES_STATE == listed and not state_dir.exists()       # 시작할 때 만들지도 열지도 않는다
    assert server.app_services_path() == release and server.APPSIG.services_path == release
    assert server.APPSIG.service_config()["services"] == []                       # 배포본의 기본값: 조사 대상 없음
    # 쓰는 쪽(AI 스택 배포의 Store)과 읽는 쪽(콘솔)이 같은 파일을 가리킨다
    assert server.AIDEPLOY.store.path("app_services") == str(listed)
    store.Store(state_dir).save_app_services("shop", ["shop-web", "shop-api"])
    assert server.app_services_path() == listed and server.APPSIG.services_path == listed
    assert server.APPSIG.service_config() == {"namespace": "shop", "target_prefix": "svc-",
                                              "services": ["shop-web", "shop-api"], "missing": False}
    store.Store(state_dir).clear_app_services()                                   # 옵션을 끈 배포, 제거
    assert server.app_services_path() == release and server.APPSIG.service_config()["services"] == []
    assert session.created == []
    # 상태 디렉터리를 환경 변수로 바꾸면 (aideploy/entry.py 와 같은 규칙) 그 자리의 파일이다
    other = tmp_path / "elsewhere"
    run_main(env={"DBOPS_AI_DEPLOY_STATE_DIR": str(other)})
    assert server.APP_SERVICES_STATE == other / "app_services.json"
    assert server.AIDEPLOY.store.path("app_services") == str(other / "app_services.json")
    # 통합 콘솔이 아니면 (--modules-config 없음) 릴리스 폴더의 파일만 읽는다
    run_main(argv=())
    assert server.APP_SERVICES_STATE is None and server.app_services_path() == release


def test_server__main_without_a_record_creates_no_aws_client_and_appends_the_hint(run_main, capsys):
    threads = threading.active_count()
    session, backend, state_dir = run_main(fail=SystemExit(f"에이전트 스택 Export 가 없습니다 ({kit.CALLER})"))
    app = server.AIDEPLOY
    assert app is not None and type(app).__name__ == "App" and Path(sys.modules[type(app).__module__].__file__).parent == CONSOLE / "aideploy"
    assert session.created == [] and backend.made == 1 and server.BE is None      # AWS 클라이언트도, 두 번째 연결 시도도 없다
    assert server.AGENT_ERROR == ("AI 인프라 연결에 실패했습니다. 환경 이름·리전·IAM 권한과 워크플로 배포 상태를 확인하세요."
                                  " 'AI 장애 대응 › AI 스택 배포' 화면에서 배포 상태를 확인하세요.")
    assert server.INFRA_PREFIX == kit.CONSOLE_PREFIX and os.environ["INFRA_PREFIX"] == kit.CONSOLE_PREFIX
    assert not state_dir.exists() and threading.active_count() == threads          # 디렉터리도 스레드도 만들지 않는다
    assert app.ctx["state_dir"] == str(state_dir.resolve()) or Path(app.ctx["state_dir"]).resolve() == state_dir.resolve()
    assert (app.ctx["env_name"], app.ctx["region"], app.ctx["mode"], app.ctx["cognito"]) == (
        server.ENV_NAME, server.REGION, "local", None)
    assert app.ctx["console_infra_prefix"] == kit.CONSOLE_PREFIX and app.ctx["skip_agent"] is False
    assert Path(app.ctx["release_root"]) == CONSOLE.parents[1] and app.ctx["python"] == sys.executable
    assert app.modules is server.MODULES and app.web is None and app._jobs is None
    out = capsys.readouterr().out
    assert "AI backend unavailable (SystemExit)" in out and "AI stack deployment screen unavailable" not in out
    assert not kit.leaks(out)


def test_server__main_connected_without_a_record_changes_nothing(run_main):
    session, backend, state_dir = run_main()
    assert server.AIDEPLOY is not None and isinstance(server.BE, kit.FakeBackend) and backend.made == 1
    assert server.AGENT_ERROR is None and server.INFRA_PREFIX == kit.CONSOLE_PREFIX and server.BE.prefix == kit.CONSOLE_PREFIX
    assert session.created == [] and not state_dir.exists()


def test_server__main_applies_a_recorded_prefix_and_rebuilds_the_backend_once(run_main):
    _, _, state_dir = run_main(argv=())                 # 상태 디렉터리의 위치만 얻는다
    write_record(state_dir)
    before = kit.tree(state_dir)
    session, backend, _ = run_main()
    assert backend.made == 2                            # main() 이 한 번, 기록된 접두사로 한 번 더
    assert server.INFRA_PREFIX == kit.PREFIX and os.environ["INFRA_PREFIX"] == kit.PREFIX
    assert isinstance(server.BE, kit.FakeBackend) and server.BE.prefix == kit.PREFIX and server.AGENT_ERROR is None
    assert server.AIDEPLOY.link.console_prefix == kit.CONSOLE_PREFIX
    assert session.created == [] and kit.tree(state_dir) == before      # 시작할 때 아무것도 쓰지 않는다
    # 연결에 실패하는 콘솔: AI 연결이 계정을 알려 주지 못하므로 STS 에 한 번 물어 기록이 이 계정의 것인지 확인한 뒤,
    # 접두사를 적용한다. 안내 문장이 이 화면을 가리킨다
    session, backend, _ = run_main(fail=SystemExit("no exports"), session=_StsSession())
    assert backend.made == 2 and server.BE is None and server.INFRA_PREFIX == kit.PREFIX
    assert server.AGENT_ERROR == link_mod.FAILED + link_mod.HINT and session.created == ["sts"]
    # 계정을 확인하지 못하면 기록의 접두사를 쓰지 않는다 ("AI 연결 새로 고침" 이 다시 확인한다)
    session, backend, _ = run_main(fail=SystemExit("no exports"))
    assert backend.made == 1 and server.BE is None and server.INFRA_PREFIX == kit.CONSOLE_PREFIX
    assert os.environ["INFRA_PREFIX"] == kit.CONSOLE_PREFIX and server.AIDEPLOY is not None
    # 접두사가 콘솔의 것과 같은 기록, 다른 환경·리전의 기록: 다시 만들지 않는다
    for changes in ({"infra_prefix": kit.CONSOLE_PREFIX}, {"env_name": "another-env"}, {"region": "eu-west-9"}):
        write_record(state_dir, **changes)
        session, backend, _ = run_main()
        assert backend.made == 1 and server.INFRA_PREFIX == kit.CONSOLE_PREFIX and session.created == [], changes


def test_server__main_does_not_apply_the_prefix_of_another_accounts_record(run_main):
    """같은 상태 디렉터리로 다른 AWS 계정에 붙은 로컬 콘솔: 디스크의 기록은 앞 계정의 배포다. 그 접두사는 이 계정의 것이 아니다."""
    _, _, state_dir = run_main(argv=())
    write_record(state_dir, account_id="123456789012")
    before = kit.tree(state_dir)
    session, backend, _ = run_main()                    # 연결된 AI 백엔드가 계정을 안다: AWS 를 부르지 않는다
    assert backend.made == 1 and server.INFRA_PREFIX == kit.CONSOLE_PREFIX and server.BE.prefix == kit.CONSOLE_PREFIX
    assert os.environ["INFRA_PREFIX"] == kit.CONSOLE_PREFIX and session.created == [] and kit.tree(state_dir) == before
    session, backend, _ = run_main(fail=SystemExit("no exports"), session=_StsSession())      # 연결이 없으면 STS 에 묻는다
    assert backend.made == 1 and server.INFRA_PREFIX == kit.CONSOLE_PREFIX and session.created == ["sts"]
    assert kit.tree(state_dir) == before


def test_server__main_with_skip_agent_changes_nothing(run_main):
    _, _, state_dir = run_main(argv=())
    write_record(state_dir)
    session, backend, _ = run_main(argv=("--modules-config", "--skip-agent"))
    assert server.AIDEPLOY is not None and backend.made == 0 and server.BE is None
    assert server.AGENT_ERROR == "AI 연결을 시작하지 않았습니다. 설치 후 --skip-agent 없이 다시 시작하세요."
    assert server.INFRA_PREFIX == kit.CONSOLE_PREFIX and os.environ["INFRA_PREFIX"] == kit.CONSOLE_PREFIX
    assert server.AIDEPLOY.ctx["skip_agent"] is True and server.AIDEPLOY.link.skip_agent is True and session.created == []


def test_server__main_survives_a_failing_load_and_prints_the_type_only(run_main, capsys):
    real = server._load_sibling

    def broken(name, relpath):
        if name == "aideploy_entry":
            raise ImportError(f"cannot load {relpath} from /opt/dbops/secret-path")
        return real(name, relpath)
    session, backend, state_dir = run_main(loader=broken)
    assert server.AIDEPLOY is None and isinstance(server.BE, kit.FakeBackend) and server.AGENT_ERROR is None
    assert server.APPROUTES is not None                 # Application Signals 화면과 콘솔의 나머지는 평소대로 시작했다
    out = capsys.readouterr().out
    assert "AI stack deployment screen unavailable (ImportError); the rest of the console starts as usual." in out
    assert "secret-path" not in out and not state_dir.exists()

    class Entry:                                        # configure() 가 실패해도 같다
        @staticmethod
        def configure(**kwargs):
            raise RuntimeError(f"bad state for {kit.CALLER}")
    run_main(loader=lambda name, relpath: Entry if name == "aideploy_entry" else real(name, relpath))
    out = capsys.readouterr().out
    assert server.AIDEPLOY is None and "unavailable (RuntimeError)" in out and not kit.leaks(out)


def test_server__main_marks_the_jobs_of_a_dead_console_as_interrupted(run_main):
    """<state>/jobs 가 이미 있으면 시작할 때 작업 실행기를 만든다: GET 요청이 기록을 고쳐 쓰는 일이 없게."""
    _, _, state_dir = run_main(argv=())
    jobs_dir = state_dir / "jobs"
    jobs_dir.mkdir(parents=True)
    dead = {"id": JOB, "kind": "ai-deploy", "title": "AI 스택 배포", "argv": [], "status": "running",
            "started": "2026-11-18T03:15:02Z", "ended": None, "exit_code": None, "step": "[4/9] 기반 스택 (bootstrap)",
            "meta": {"by": "x", "request_id": kit.TOKEN}, "pgid": 2 ** 22 + 4321}
    (jobs_dir / f"{JOB}.json").write_text(json.dumps(dead), encoding="utf-8")
    threads = threading.active_count()
    session, _, _ = run_main()
    assert server.AIDEPLOY._jobs is not None and server.AIDEPLOY._jobs.running() is None
    assert json.loads((jobs_dir / f"{JOB}.json").read_text())["status"] == "interrupted"
    assert threading.active_count() == threads and session.created == []
    assert sorted(p.name for p in state_dir.iterdir()) == ["jobs"]


def test_server__main_in_web_mode_hands_over_the_cognito_settings(run_main):
    cfg = {"user_pool_id": "us-east-1_EXAMPLE", "client_id": "exampleclientid", "approver_group": "db-approvers",
           "account_id": kit.ACCOUNT}
    session, _, _ = run_main(argv=("--web", "--bind", ALL_INTERFACES, "--modules-config"), web_cfg=cfg,
                             env={"WEB_CONFIG_PARAM": "/example/web-config"}, session=_NoAwsSession(allowed={"ssm"}))
    app = server.AIDEPLOY
    assert app is not None and app.web is server.WEB and app.web_mode is True and session.created == ["ssm"]
    assert app.ctx["mode"] == "web" and app.ctx["local_profile"] is None
    assert app.ctx["cognito"] == {"user_pool_id": "us-east-1_EXAMPLE", "client_id": "exampleclientid",
                                  "approver_group": "db-approvers"}


def test_server__state_directory_can_be_moved_for_tests(run_main, tmp_path):
    elsewhere = tmp_path / "elsewhere" / "ai-deploy"
    _, _, default = run_main(env={"DBOPS_AI_DEPLOY_STATE_DIR": str(elsewhere)})
    assert server.AIDEPLOY.ctx["state_dir"] == str(elsewhere) and not elsewhere.exists() and not default.exists()


def test_server__real_wiring_answers_without_aws_and_never_shows_an_exception_text(run_main, serve):
    """main() 이 만든 실제 App (실제 model · plan · store · discovery · preflight · cfn) 을 실제 HTTP 서버에 건다.
    AWS 클라이언트는 만들 수 없다: 작업 목록은 답하고, AWS 가 필요한 경로는 정해진 문장으로만 실패한다."""
    session, _, state_dir = run_main(fail=SystemExit("no exports"))
    app, modules = server.AIDEPLOY, server.MODULES
    port = serve(app, be=None, modules=modules)
    assert call_json(port, "GET", "/api/ai-deploy/jobs") == (200, {"jobs": []})
    assert session.created == [] and not state_dir.exists()
    for method, path, body in (("GET", "/api/ai-deploy/status", None), ("GET", "/api/ai-deploy/draft", None),
                               ("GET", "/api/ai-deploy/inventory", None), ("GET", "/api/ai-deploy/plan", None),
                               ("POST", "/api/ai-deploy/recover", {"confirm": server.ENV_NAME})):
        status, _, payload = call(port, method, path, body)
        text = payload.decode("utf-8")
        assert status in (400, 500, 502) and json.loads(text)["code"] in ("internal", "aws_error", "bad_request"), path
        assert "unexpected boto3 client" not in text and not kit.leaks(text), path
    assert "cloudformation" in session.created and not state_dir.exists()      # 처음 쓸 때에야 클라이언트를 만들려 했다
    status, body = call_json(port, "POST", "/api/ai-deploy/deploy", {"confirm": "wrong", "digest": "0" * 64})
    assert (status, body["code"]) == (400, "confirm_mismatch") and not state_dir.exists()


# ───────────────────────────── 넣은 줄과 불러오는 방식 ─────────────────────────────

def _route_branch_position(source: str, method_name: str):
    """→ (우리 분기의 자리, 같은 블록에서 처음 나오는 `if BE is None:` 의 자리, 우리 분기의 마지막 문장).

    같은 블록(메서드의 try 본문)에 나란히 있는 문장만 센다: 다른 경로의 블록 안에 든 BE 검사는 우리 분기를 막지 않는다.
    """
    tree = ast.parse(source)
    handler = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Handler")
    method = next(node for node in handler.body if isinstance(node, ast.FunctionDef) and node.name == method_name)
    wanted = "AIDEPLOY is not None and path.startswith('/api/ai-deploy/')"
    for node in ast.walk(method):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            tests = [ast.unparse(item.test) if isinstance(item, ast.If) else None for item in block]
            if wanted in tests:
                assert tests.count(wanted) == 1
                ours = tests.index(wanted)
                gate = tests.index("BE is None") if "BE is None" in tests else None
                return ours, gate, ast.unparse(block[ours].body[-1])
    raise AssertionError(f"{method_name}: /api/ai-deploy/ 분기가 없다")


def test_server__both_route_branches_come_before_the_backend_check_of_their_method():
    """server.py 에 넣은 것 가운데 뜻이 있는 두 가지만 본다: GET · POST 의 /api/ai-deploy/ 분기가 그 메서드의
    `BE is None` 검사(AI 연결이 없으면 503 으로 답하는 곳)보다 앞이고, main() 이 AIDEPLOY 를 전역으로 채운다.

    앞뒤 줄, 줄 수, 다른 함수의 이름은 보지 않는다: server.py 는 다른 기능도 고치는 파일이라 그런 것을 고정하면
    이 기능과 무관한 수정에 이 시험이 깨진다. 동작은 위의 HTTP 시험들이 본다.
    """
    source = (CONSOLE / "server.py").read_text(encoding="utf-8")
    for name, call in (("do_GET", "AIDEPLOY.handle_get(self, path)"), ("do_POST", "AIDEPLOY.handle_post(self, path)")):
        ours, gate, last = _route_branch_position(source, name)
        assert gate is not None and ours < gate, name
        assert last == "return " + call, name
    main = next(node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef) and node.name == "main")
    assert any(isinstance(node, ast.Global) and "AIDEPLOY" in node.names for node in ast.walk(main))
    # 이 검사가 실제로 가려내는지 작은 본보기로 본다: 분기가 BE 검사 뒤에 있으면 걸리고, 다른 경로가 자기 블록 안에서
    # BE 를 보는 것은 (우리 분기보다 앞에 있어도) 걸리지 않는다
    ours_lines = ["if AIDEPLOY is not None and path.startswith('/api/ai-deploy/'):", "    return AIDEPLOY.handle_get(self, path)"]
    gate_lines = ["if BE is None:", "    return self._json(503, {})"]
    other_lines = ["if path == '/api/other-feature':", "    if BE is None:", "        return self._json(503, {})",
                   "    return self._json(200, {})"]

    def sample(*blocks) -> str:
        body = "\n".join("            " + line for block in blocks for line in block)
        return "class Handler:\n    def do_GET(self):\n        try:\n" + body + "\n        except Exception:\n            pass\n"

    assert _route_branch_position(sample(ours_lines, gate_lines), "do_GET")[:2] == (0, 1)
    assert _route_branch_position(sample(gate_lines, ours_lines), "do_GET")[:2] == (1, 0)             # 뒤로 밀린 분기
    assert _route_branch_position(sample(other_lines, ours_lines, gate_lines), "do_GET")[:2] == (1, 2)
    assert _route_branch_position(sample(ours_lines), "do_GET")[1] is None
    with pytest.raises(AssertionError):
        _route_branch_position(sample(gate_lines), "do_GET")


def test_server__entry_imports_nothing_of_the_console_at_module_level():
    """중앙 콘솔은 server.py 를 ai-agent/console 이 sys.path 에 없는 채로 실행한다. entry.py 는 경로로 불리고,
    패키지는 configure() 안에서만 import 한다."""
    tree = ast.parse((CONSOLE / "aideploy" / "entry.py").read_text(encoding="utf-8"))
    top = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top += [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            top.append((node.module or "").split(".")[0])
    assert top and set(top) <= set(sys.stdlib_module_names)
    module = server._load_sibling("aideploy_entry", "aideploy/entry.py")
    assert callable(module.configure) and "aideploy_entry" not in sys.modules
    assert module._on_path(CONSOLE) is True and module._on_path(CONSOLE / "no-such-dir") is False


def test_server__configure_adds_the_console_directory_to_sys_path_only_when_absent(monkeypatch, tmp_path):
    module = server._load_sibling("aideploy_entry", "aideploy/entry.py")
    config = tmp_path / "state" / "gateway" / "modules.json"
    config.parent.mkdir(parents=True)
    config.write_text("{}")
    state = {"SESSION": _NoAwsSession(), "REGION": server.REGION, "ENV_NAME": server.ENV_NAME, "INFRA_PREFIX": kit.CONSOLE_PREFIX,
             "MODULES": kit.SpyModules(), "WEB": None, "Backend": None, "BE": object(), "AGENT_ERROR": None}
    monkeypatch.setenv("INFRA_PREFIX", kit.CONSOLE_PREFIX)
    monkeypatch.delenv("DBOPS_AI_DEPLOY_STATE_DIR", raising=False)
    stripped = [entry for entry in sys.path if not entry or os.path.realpath(entry) != os.path.realpath(CONSOLE)]
    monkeypatch.setattr(sys, "path", list(stripped))
    app = module.configure(state=state, web_config=None, modules_config=config, skip_agent=False)
    assert sys.path == [*stripped, str(CONSOLE)]        # 맨 뒤에 한 번만 더한다
    module.configure(state=state, web_config=None, modules_config=config, skip_agent=False)
    assert sys.path == [*stripped, str(CONSOLE)]
    assert "lab_enabled" not in app.ctx and state["BE"] is not None and state["AGENT_ERROR"] is None
    assert state["SESSION"].created == [] and not (tmp_path / "state" / "ai-deploy").exists()
