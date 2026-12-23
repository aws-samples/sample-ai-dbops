"""
웹 콘솔 모드(server.py --web, web_auth.py) 오프라인 시험. AWS·Cognito 호출 없음:
Backend 는 가짜 객체, Cognito 토큰 엔드포인트·JWKS 는 함수로 대체하고 실제 HTTP 서버(127.0.0.1 임의 포트)에 요청한다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests
"""

import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(CONSOLE.parent / "workflow" / "tests"))

import server  # noqa: E402
import web_auth  # noqa: E402
from jwt_testkit import RsaKey, make_jwt  # noqa: E402

REGION = "us-east-1"
POOL = "us-east-1_AbCdEf123"
USE_ID = "id"                   # Cognito JWT 의 token_use 클레임 값
FAKE_ACCESS_JWT = "x"           # 토큰 교환 응답의 자리표시자 (서명된 JWT 가 아니다)
BEARER = "Bearer"
CLIENT = "1example23456789abcdefghij"
ISS = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
HOST = "d111111abcdef8.cloudfront.net"
DOMAIN = "dbops-agent-console-1a2b3c4d.auth.us-east-1.amazoncognito.com"
KEY = RsaKey(seed=21)
CLOCK = {"now": 1_800_000_000.0}


class FakeBackend:
    state_machine = "arn:aws:states:us-east-1:123456789012:stateMachine:dbops-agent-incident"
    me = {"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/dbops-agent-console-web/i-0"}
    targets = [{"target_id": "integrated-db-monitoring-postgresql-cluster", "engine": "postgresql", "kind": "cluster"}]

    def __init__(self):
        self.started, self.approved = [], []

    def incidents(self):
        return []

    def start(self, target_id, symptom, requested_by, incident_time=""):
        self.started.append({"target_id": target_id, "requested_by": requested_by,
                             "incident_time": incident_time})
        return {"outcome": "STARTED", "incident_id": "INC-20261105T000000Z-0123abcd"}

    def approve(self, incident_id, decisions, comment, id_token=None):
        self.approved.append({"incident_id": incident_id, "id_token": id_token})
        return {"ok": True}


class Cognito:
    """토큰 엔드포인트 대역. authorize URL 의 nonce 로 ID 토큰을 만든다."""

    def __init__(self):
        self.groups = ["dbops-approver"]
        self.nonce = None
        self.calls = []

    def post(self, url, form):
        self.calls.append((url, form))
        assert url == f"https://{DOMAIN}/oauth2/token"
        assert form["grant_type"] == "authorization_code" and form["code_verifier"]
        if form["code"] != "good-code":
            raise web_auth.AuthError("토큰 교환 실패: HTTPError")
        claims = {"sub": "a1b2c3d4-0000-1111-2222-333344445555", "iss": ISS, "aud": CLIENT, "token_use": USE_ID,
                  "iat": int(CLOCK["now"]), "exp": int(CLOCK["now"]) + 3600, "email": "alice@example.com",
                  "cognito:groups": self.groups, "nonce": self.nonce}
        return {"id_token": make_jwt(KEY, claims), "access_token": FAKE_ACCESS_JWT, "token_type": BEARER}


@pytest.fixture
def web(monkeypatch, tmp_path):
    (tmp_path / "index.html").write_text("<!doctype html><title>console</title>")
    monkeypatch.setattr(server, "STATIC_DIR", tmp_path)
    cognito = Cognito()
    clock = lambda: CLOCK["now"]  # noqa: E731
    verifier = web_auth.CognitoVerifier(REGION, POOL, CLIENT, fetch=lambda url: {"keys": [KEY.jwk("k1")]}, clock=clock)
    cfg = {"user_pool_id": POOL, "client_id": CLIENT, "domain": DOMAIN, "public_host": HOST,
           "approver_group": "dbops-approver"}
    auth = web_auth.WebAuth(cfg, REGION, post=cognito.post, clock=clock, verifier=verifier)
    be = FakeBackend()
    monkeypatch.setattr(server, "WEB", auth)
    monkeypatch.setattr(server, "BE", be)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {"port": srv.server_address[1], "auth": auth, "cognito": cognito, "be": be}
    srv.shutdown()
    srv.server_close()


def req(env, method, path, host=HOST, cookie=None, origin=None, body=None, conn=None):
    c = conn or http.client.HTTPConnection("127.0.0.1", env["port"], timeout=5)
    headers = {"Host": host}
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = origin
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse()
    payload = r.read()
    return r, payload


def login(env, groups=("dbops-approver",)) -> str:
    """로그인 전체 흐름 → 세션 쿠키 문자열."""
    env["cognito"].groups = list(groups)
    r, _ = req(env, "GET", "/auth/login")
    assert r.status == 302
    loc = urlparse(r.getheader("Location"))
    q = {k: v[0] for k, v in parse_qs(loc.query).items()}
    assert loc.netloc == DOMAIN and loc.path == "/oauth2/authorize"
    assert q["redirect_uri"] == f"https://{HOST}/auth/callback" and q["code_challenge_method"] == "S256"
    env["cognito"].nonce = q["nonce"]
    login_cookie = r.getheader("Set-Cookie").split(";")[0]
    r, _ = req(env, "GET", f"/auth/callback?code=good-code&state={q['state']}", cookie=login_cookie)
    assert r.status == 302 and r.getheader("Location") == "/#/new"
    cookies = r.headers.get_all("Set-Cookie")
    sid = next(c for c in cookies if c.startswith(web_auth.SESSION_COOKIE + "="))
    assert "HttpOnly" in sid and "Secure" in sid and "SameSite=Lax" in sid
    return sid.split(";")[0]


def test_no_session_redirects_and_401(web):
    r, _ = req(web, "GET", "/")
    assert r.status == 302 and r.getheader("Location") == "/auth/login"
    assert r.getheader("Strict-Transport-Security")
    r, body = req(web, "GET", "/api/config")
    assert r.status == 401 and json.loads(body)["error"] == "login_required"


def test_wrong_host_rejected(web):
    for host in ("127.0.0.1", "evil.example.com", "d222.cloudfront.net"):
        r, _ = req(web, "GET", "/api/config", host=host)
        assert r.status == 403


def test_login_flow_and_config(web):
    sid = login(web)
    r, _ = req(web, "GET", "/", cookie=sid)
    assert r.status == 200
    r, body = req(web, "GET", "/api/config", cookie=sid)
    cfg = json.loads(body)
    assert r.status == 200 and cfg["mode"] == "web" and cfg["user"] == "alice@example.com"
    assert cfg["can_approve"] is True and "lab_enabled" not in cfg
    assert "account" not in cfg and "caller" not in cfg     # 계정 ID·역할 ARN 은 브라우저로 보내지 않는다


def test_callback_requires_same_browser_and_valid_state(web):
    r, _ = req(web, "GET", "/auth/login")
    q = {k: v[0] for k, v in parse_qs(urlparse(r.getheader("Location")).query).items()}
    web["cognito"].nonce = q["nonce"]
    # 로그인 쿠키 없음 (다른 브라우저에서 콜백 링크를 연 경우)
    r, _ = req(web, "GET", f"/auth/callback?code=good-code&state={q['state']}")
    assert r.status == 400
    # 쿠키와 state 가 같아도 서버가 모르는 state
    r, _ = req(web, "GET", "/auth/callback?code=good-code&state=forged", cookie=f"{web_auth.LOGIN_COOKIE}=forged")
    assert r.status == 400
    # 사용자가 Cognito 화면에서 취소
    r, _ = req(web, "GET", "/auth/callback?error=access_denied")
    assert r.status == 400


def test_callback_nonce_mismatch(web):
    r, _ = req(web, "GET", "/auth/login")
    q = {k: v[0] for k, v in parse_qs(urlparse(r.getheader("Location")).query).items()}
    web["cognito"].nonce = "other"
    cookie = r.getheader("Set-Cookie").split(";")[0]
    r, body = req(web, "GET", f"/auth/callback?code=good-code&state={q['state']}", cookie=cookie)
    assert r.status == 400 and "nonce" in body.decode()


def test_state_is_single_use(web):
    r, _ = req(web, "GET", "/auth/login")
    q = {k: v[0] for k, v in parse_qs(urlparse(r.getheader("Location")).query).items()}
    web["cognito"].nonce = q["nonce"]
    cookie = r.getheader("Set-Cookie").split(";")[0]
    r1, _ = req(web, "GET", f"/auth/callback?code=good-code&state={q['state']}", cookie=cookie)
    r2, _ = req(web, "GET", f"/auth/callback?code=good-code&state={q['state']}", cookie=cookie)
    assert r1.status == 302 and r2.status == 400


def test_post_requires_same_origin(web):
    sid = login(web)
    body = {"target_id": "integrated-db-monitoring-postgresql-cluster", "symptom": "느림"}
    r, _ = req(web, "POST", "/api/incidents", cookie=sid, origin="https://evil.example.com", body=body)
    assert r.status == 401
    r, _ = req(web, "POST", "/api/incidents", cookie=sid, origin=f"https://{HOST}", body=body)
    assert r.status == 202
    # 인시던트 시작자는 로그인 사용자 (EC2 역할 ARN 이 아님)
    assert web["be"].started[-1]["requested_by"] == "cognito:alice@example.com#a1b2c3d4"
    assert web["be"].started[-1]["incident_time"] == ""
    # 증상이 보인 시각은 그대로 Step Functions 입력으로 넘긴다 (형식 검사는 Intake)
    body = {**body, "incident_time": "2026-11-09T12:00:00Z"}
    r, _ = req(web, "POST", "/api/incidents", cookie=sid, origin=f"https://{HOST}", body=body)
    assert r.status == 202 and web["be"].started[-1]["incident_time"] == "2026-11-09T12:00:00Z"


def test_approval_needs_group_and_forwards_token(web):
    path = "/api/incidents/INC-20261105T000000Z-0123abcd/approval"
    body = {"decisions": {"S1": "approve"}}
    viewer = login(web, groups=())
    r, _ = req(web, "POST", path, cookie=viewer, origin=f"https://{HOST}", body=body)
    assert r.status == 403 and not web["be"].approved
    approver = login(web)
    r, _ = req(web, "POST", path, cookie=approver, origin=f"https://{HOST}", body=body)
    assert r.status == 200
    sent = web["be"].approved[-1]
    assert sent["id_token"] and sent["id_token"].count(".") == 2   # 승인 Lambda 가 다시 검증할 ID 토큰


def test_logout_and_expiry(web):
    sid = login(web)
    r, _ = req(web, "GET", "/auth/logout", cookie=sid)
    loc = urlparse(r.getheader("Location"))
    assert r.status == 302 and loc.netloc == DOMAIN and loc.path == "/logout"
    r, _ = req(web, "GET", "/api/config", cookie=sid)
    assert r.status == 401
    sid = login(web)
    CLOCK["now"] += 3601
    try:
        r, _ = req(web, "GET", "/api/config", cookie=sid)
        assert r.status == 401
    finally:
        CLOCK["now"] -= 3601


def test_session_not_reused_across_requests_on_same_connection(web):
    """CloudFront 는 여러 사용자 요청을 한 연결로 보낸다. 앞 요청의 세션이 다음 요청에 남으면 안 된다."""
    sid = login(web)
    conn = http.client.HTTPConnection("127.0.0.1", web["port"], timeout=5)
    r, _ = req(web, "GET", "/api/config", cookie=sid, conn=conn)
    assert r.status == 200
    r, _ = req(web, "GET", "/api/config", conn=conn)
    assert r.status == 401
    conn.close()


def test_garbage_session_cookie(web):
    for c in (f"{web_auth.SESSION_COOKIE}=", f"{web_auth.SESSION_COOKIE}=../../etc", f"{web_auth.SESSION_COOKIE}=" + "a" * 43):
        r, _ = req(web, "GET", "/api/config", cookie=c)
        assert r.status == 401


def test_local_mode_unchanged(monkeypatch):
    """--web 이 아니면 기존 로컬 콘솔 규칙 그대로 (127.0.0.1 + 1회용 토큰)."""
    monkeypatch.setattr(server, "WEB", None)
    monkeypatch.setattr(server, "BE", FakeBackend())
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = {"port": srv.server_address[1]}
    try:
        r, _ = req(env, "GET", "/api/config", host="127.0.0.1")
        assert r.status == 401
        c = http.client.HTTPConnection("127.0.0.1", env["port"], timeout=5)
        c.request("GET", "/api/config", headers={"Host": "127.0.0.1", "X-Console-Token": server.TOKEN})
        r = c.getresponse()
        cfg = json.loads(r.read())
        assert r.status == 200 and cfg["mode"] == "local" and cfg["account"] == "123456789012"
        r, _ = req(env, "GET", "/auth/login", host="127.0.0.1")
        assert r.status != 302                       # 로컬 모드에는 로그인 경로가 없다
    finally:
        srv.shutdown()
        srv.server_close()


def test_cookie_helpers():
    assert web_auth.parse_cookies("a=1; __Host-dbops-sid=xyz; b=2")["__Host-dbops-sid"] == "xyz"
    assert web_auth.parse_cookies(None) == {}
    c = web_auth.cookie(web_auth.SESSION_COOKIE, "v", 10)
    assert c.startswith("__Host-dbops-sid=v; Path=/; Secure; HttpOnly") and "Domain" not in c
