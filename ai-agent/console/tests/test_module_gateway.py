"""Actual HTTP + signed Cognito test tokens; AWS and module operations are stubbed."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_web_mode as wm
from test_web_mode import web
import server
from module_gateway import Modules


@pytest.fixture
def unified(web, monkeypatch, tmp_path):
    calls = []
    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_GET(self):
            calls.append((self.path, dict(self.headers), None))
            self.reply()
        def do_POST(self):
            calls.append((self.path, dict(self.headers), self.rfile.read(int(self.headers.get("Content-Length", 0)))))
            self.reply()
        def reply(self):
            data = json.dumps({"ok": True, "path": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "upstream-secret=must-not-escape")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    cookie = wm.login(web, groups=("dbops-installers", "dbops-central-editor"))
    secret = tmp_path / "secret"
    secret.write_text("s" * 48)
    secret.chmod(0o600)
    endpoint = {"origin": f"http://127.0.0.1:{upstream.server_port}", "secret_file": str(secret)}
    modules = Modules({"installer": endpoint, "central": endpoint})
    monkeypatch.setattr(server, "MODULES", modules)
    yield {**web, "cookie": cookie, "calls": calls, "upstream": upstream, "modules": modules}
    upstream.shutdown()
    upstream.server_close()


def test_authentication_precedes_both_proxies(unified):
    for path in ("/api/installer/overview", "/api/central/session"):
        response, _ = wm.req(unified, "GET", path)
        assert response.status == 401
    assert not unified["calls"]


def test_ai_absent_preserves_module_config_and_apis(unified, monkeypatch):
    monkeypatch.setattr(server, "BE", None)
    monkeypatch.setattr(server, "AGENT_ERROR", "not deployed")
    response, data = wm.req(unified, "GET", "/api/config", cookie=unified["cookie"])
    config = json.loads(data)
    assert response.status == 200 and config["modules"]["agent"]["ready"] is False
    assert config["modules"]["installer"] == {"enabled": True, "can_write": True}
    assert config["modules"]["central"]["role"] == "editor"
    for path in ("/api/installer/overview", "/api/central/session"):
        response, _ = wm.req(unified, "GET", path, cookie=unified["cookie"])
        assert response.status == 200
    response, _ = wm.req(unified, "GET", "/api/incidents", cookie=unified["cookie"])
    assert response.status == 503


def test_proxy_rewrites_identity_path_and_drops_cookies(unified):
    conn = http.client.HTTPConnection("127.0.0.1", unified["port"], timeout=5)
    conn.request("POST", "/api/central/settings-changes?scope=test", body=b"{}", headers={
        "Host": wm.HOST, "Origin": "https://" + wm.HOST, "Cookie": unified["cookie"],
        "Content-Type": "application/json", "X-DBOps-Role": "admin", "X-DBOps-User": "attacker",
        "X-DBOps-Federation-Secret": "wrong", "X-CSRF-Token": "session-csrf",
    })
    response = conn.getresponse()
    assert response.status == 200
    assert response.getheader("Set-Cookie") is None
    response.read()
    path, headers, body = unified["calls"][-1]
    assert path == "/api/settings-changes?scope=test" and body == b"{}"
    assert headers["X-DBOps-Role"] == "editor" and headers["X-DBOps-User"] != "attacker"
    assert headers["X-DBOps-Federation-Secret"] == "s" * 48
    assert headers["X-CSRF-Token"] == "session-csrf"
    assert "Cookie" not in headers and "Authorization" not in headers
    assert len(headers["X-DBOps-Session"]) == 64
    conn.close()


def test_installer_permission_is_not_ai_approval_permission(unified):
    session = unified["auth"].session(unified["cookie"].partition("=")[2])
    session["claims"]["cognito:groups"] = ["dbops-approver", "dbops-central-admin"]
    response, _ = wm.req(unified, "POST", "/api/installer/deploy",
                         cookie=unified["cookie"], origin="https://" + wm.HOST, body={})
    assert response.status == 403 and not unified["calls"]
    response, _ = wm.req(unified, "GET", "/api/installer/jobs", cookie=unified["cookie"])
    assert response.status == 200


@pytest.mark.parametrize("origin", [None, "https://evil.example"])
def test_cookie_writes_require_same_origin(unified, origin):
    response, _ = wm.req(unified, "POST", "/api/installer/deploy",
                         cookie=unified["cookie"], origin=origin, body={})
    assert response.status in (401, 403) and not unified["calls"]


def test_upstream_unavailable_is_retryable(unified):
    endpoint, secret = unified["modules"].endpoints["installer"]
    from urllib.parse import urlsplit
    unified["modules"].endpoints["installer"] = (urlsplit("http://127.0.0.1:1"), secret)
    response, data = wm.req(unified, "GET", "/api/installer/jobs", cookie=unified["cookie"])
    assert response.status == 503 and json.loads(data)["code"] == "module_unavailable"
    unified["modules"].endpoints["installer"] = endpoint, secret
    response, _ = wm.req(unified, "GET", "/api/installer/jobs", cookie=unified["cookie"])
    assert response.status == 200


def test_logout_revokes_both_modules(unified):
    unified["auth"].end(unified["cookie"].partition("=")[2])
    for name in ("installer", "central"):
        response, _ = wm.req(unified, "GET", f"/api/{name}/session", cookie=unified["cookie"])
        assert response.status == 401
    assert not unified["calls"]


def test_destinations_and_secret_permissions_fail_closed(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("s" * 48)
    secret.chmod(0o600)
    for origin in ("https://example.org", "http://127.0.0.1:8765/path", "http://user@127.0.0.1:8765"):
        with pytest.raises(ValueError):
            Modules({"central": {"origin": origin, "secret_file": str(secret)}})
    secret.chmod(0o644)
    with pytest.raises(ValueError):
        Modules({"central": {"origin": "http://127.0.0.1:8765", "secret_file": str(secret)}})


def test_verified_email_is_forwarded_only_from_verified_claims_never_from_browser(unified):
    def call(claims_patch):
        session = unified["auth"].session(unified["cookie"].partition("=")[2])
        session["claims"].pop("email", None)
        session["claims"].pop("email_verified", None)
        session["claims"].update(claims_patch)
        conn = http.client.HTTPConnection("127.0.0.1", unified["port"], timeout=5)
        conn.request("GET", "/api/central/session", headers={
            "Host": wm.HOST, "Cookie": unified["cookie"], "X-DBOps-Verified-Email": "attacker@example.com"})
        conn.getresponse().read()
        conn.close()
        return unified["calls"][-1][1]
    assert "X-DBOps-Verified-Email" not in call({})
    assert "X-DBOps-Verified-Email" not in call({"email": "me@example.com", "email_verified": "false"})
    assert "X-DBOps-Verified-Email" not in call({"email": "bad addr", "email_verified": True})
    assert call({"email": "Me@Example.com", "email_verified": "true"})["X-DBOps-Verified-Email"] == "me@example.com"


def test_verified_email_helper_requires_verified_flag_and_valid_address():
    from module_gateway import verified_email
    assert verified_email({"email": "A@B.co", "email_verified": True}) == "a@b.co"
    assert verified_email({"email": "a@b.co", "email_verified": "true"}) == "a@b.co"
    for claims in (None, {}, {"email": "a@b.co"}, {"email": "a@b.co", "email_verified": "false"},
                   {"email": "a@b.co", "email_verified": 1}, {"email": "a b@c.co", "email_verified": True},
                   {"email": "a@b.co\r\nX: 1", "email_verified": True}):
        assert verified_email(claims) is None
