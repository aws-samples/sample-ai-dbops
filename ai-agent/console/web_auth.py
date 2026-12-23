"""
웹 콘솔 로그인 (server.py --web). CloudFront → 프라이빗 EC2 로 콘솔을 열 때만 쓴다. 로컬 콘솔(1회용 토큰)은 그대로다.

흐름 (OAuth 2.0 Authorization Code + PKCE, Cognito 관리형 로그인)
  1) /auth/login    : state·nonce·PKCE verifier 를 만들어 서버에 보관하고 Cognito 로그인 화면으로 보낸다.
                      state 는 __Host-dbops-login 쿠키에도 넣어, 콜백이 같은 브라우저에서 왔는지 확인한다 (로그인 CSRF 방지)
  2) /auth/callback : code 를 Cognito 토큰 엔드포인트에서 ID 토큰으로 바꾸고 cognito_jwt 로 검증한다.
                      세션 ID(무작위) 만 HttpOnly 쿠키로 보내고, 토큰은 서버 메모리에만 둔다 (브라우저 JS 가 토큰을 못 읽음)
  3) 이후 요청      : 쿠키의 세션 ID → 검증된 클레임. 토큰 만료 시각이 지나면 세션을 지운다
  4) /auth/logout   : 세션을 지우고 Cognito 로그아웃으로 보낸다

설정은 SSM 파라미터(JSON, web/console-web.yaml 이 만든다)에서 읽는다:
  {"user_pool_id", "client_id", "domain", "public_host", "approver_group"}
"""

import base64
import hashlib
import importlib.util
import json
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPRedirectHandler, HTTPSHandler,
                            OpenerDirector, ProxyHandler, Request, UnknownHandler)

# 승인 Lambda 와 같은 검증 코드를 쓴다. workflow/src 를 sys.path 에 넣으면 같은 이름 모듈(common 등)이
# 콘솔 모듈을 가릴 수 있어 파일 하나만 불러온다 (agent_api 의 checks.py 와 같은 방식)
_JWT_MODULE_NAME = "_dbops_console_cognito_jwt"
_spec = importlib.util.spec_from_file_location(
    _JWT_MODULE_NAME, Path(__file__).resolve().parents[1] / "workflow" / "src" / "cognito_jwt.py")
_jwt = importlib.util.module_from_spec(_spec)
sys.modules[_JWT_MODULE_NAME] = _jwt
_spec.loader.exec_module(_jwt)
CognitoVerifier, TokenError, principal = _jwt.CognitoVerifier, _jwt.TokenError, _jwt.principal

SESSION_COOKIE = "__Host-dbops-sid"
LOGIN_COOKIE = "__Host-dbops-login"
LOGIN_TTL = 600          # 로그인 화면에 머무를 수 있는 시간 (초)
MAX_PENDING = 1000
MAX_SESSIONS = 500
_HOST_RE = re.compile(r"^[a-z0-9.-]{1,253}$")
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


class AuthError(Exception):
    pass


def _open_https(request, *, timeout, context=None):
    """https 주소만 연다 (urlopen 과 같은 프록시 · 리디렉트 · HTTP 오류 처리, 같은 SSL 컨텍스트).

    file:// · ftp:// · data: 같은 다른 스킴은 처리기가 없어 열리지 않는다 (리디렉트로 넘어가도 마찬가지)."""
    url = request.full_url if isinstance(request, Request) else request
    scheme = urlsplit(url).scheme.lower()
    if scheme != "https":
        raise URLError(f"only https URLs are allowed (scheme={scheme or '-'})")
    opener = OpenerDirector()
    for handler in (ProxyHandler(), UnknownHandler(), HTTPDefaultErrorHandler(), HTTPRedirectHandler(),
                    HTTPErrorProcessor(), HTTPSHandler(context=context)):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)


def _post_form(url: str, form: dict) -> dict:
    req = Request(url, data=urlencode(form).encode(), method="POST",
                  headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with _open_https(req, timeout=10) as r:
            return json.loads(r.read(65536))
    except OSError as e:   # HTTPError 포함. 응답 본문(오류 설명)은 남기지 않는다
        raise AuthError(f"토큰 교환 실패: {type(e).__name__}") from None


def parse_cookies(header: str | None) -> dict:
    out = {}
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k:
            out.setdefault(k, v)
    return out


def cookie(name: str, value: str, max_age: int) -> str:
    # __Host- 접두사: Secure + Path=/ + Domain 없음 이어야 브라우저가 받는다
    return f"{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={max(0, int(max_age))}"


class WebAuth:
    def __init__(self, cfg: dict, region: str, post=_post_form, clock=time.time, verifier=None):
        for k in ("user_pool_id", "client_id", "domain", "public_host"):
            if not isinstance(cfg.get(k), str) or not cfg[k]:
                raise ValueError(f"웹 콘솔 설정에 {k} 가 없습니다")
        if not _HOST_RE.match(cfg["domain"]) or not _HOST_RE.match(cfg["public_host"]):
            raise ValueError("domain / public_host 형식 오류")
        self.client_id = cfg["client_id"]
        self.domain = cfg["domain"]
        self.public_host = cfg["public_host"]
        self.approver_group = cfg.get("approver_group") or "dbops-approver"
        self.verifier = verifier or CognitoVerifier(region, cfg["user_pool_id"], cfg["client_id"])
        self._post, self._clock = post, clock
        self._pending: dict[str, dict] = {}
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()

    @property
    def origin(self) -> str:
        return f"https://{self.public_host}"

    @property
    def redirect_uri(self) -> str:
        return f"{self.origin}/auth/callback"

    # ── 로그인 시작 ──
    def begin(self) -> tuple[str, str]:
        """→ (Cognito 로그인 URL, state). state 는 쿠키로도 보낸다."""
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        now = self._clock()
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if v["at"] > now - LOGIN_TTL}
            if len(self._pending) >= MAX_PENDING:
                raise AuthError("로그인 요청이 너무 많습니다. 잠시 후 다시 시도하세요")
            self._pending[state] = {"nonce": nonce, "verifier": verifier, "at": now}
        q = urlencode({"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
                       "scope": "openid email", "state": state, "nonce": nonce,
                       "code_challenge": challenge, "code_challenge_method": "S256"})
        return f"https://{self.domain}/oauth2/authorize?{q}", state

    # ── 콜백 ──
    def complete(self, code: str, state: str, cookie_state: str) -> tuple[str, dict]:
        """→ (세션 ID, 클레임). 실패하면 AuthError."""
        if not code or not state or len(code) > 2048 or len(state) > 128:
            raise AuthError("로그인 응답 형식 오류")
        if not secrets.compare_digest(state, cookie_state or ""):
            raise AuthError("로그인을 시작한 브라우저가 아닙니다")
        with self._lock:
            p = self._pending.pop(state, None)
        if not p or p["at"] < self._clock() - LOGIN_TTL:
            raise AuthError("로그인 요청이 만료되었습니다. 다시 로그인하세요")
        tokens = self._post(f"https://{self.domain}/oauth2/token", {
            "grant_type": "authorization_code", "client_id": self.client_id, "code": code,
            "redirect_uri": self.redirect_uri, "code_verifier": p["verifier"]})
        id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
        try:
            claims = self.verifier.verify(id_token)
        except TokenError as e:
            raise AuthError(f"ID 토큰 검증 실패: {e}") from None
        if not secrets.compare_digest(str(claims.get("nonce", "")), p["nonce"]):
            raise AuthError("nonce 가 맞지 않습니다")
        sid = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            self._sessions = {k: v for k, v in self._sessions.items() if v["exp"] > now}
            if len(self._sessions) >= MAX_SESSIONS:
                raise AuthError("동시 로그인 수 한도를 넘었습니다")
            self._sessions[sid] = {"id_token": id_token, "claims": claims, "exp": float(claims["exp"])}
        return sid, claims

    # ── 요청마다 ──
    def session(self, sid: str | None) -> dict | None:
        """세션 ID → {"id_token", "claims", "exp"} (만료되면 None)."""
        if not sid or not _SID_RE.match(sid):
            return None
        with self._lock:
            s = self._sessions.get(sid)
            if s and s["exp"] <= self._clock():
                del self._sessions[sid]
                s = None
        return s

    def end(self, sid: str | None) -> str:
        """세션을 지우고 Cognito 로그아웃 URL 을 돌려준다."""
        with self._lock:
            self._sessions.pop(sid or "", None)
        q = urlencode({"client_id": self.client_id, "logout_uri": f"{self.origin}/auth/signed-out"})
        return f"https://{self.domain}/logout?{q}"

    def is_approver(self, claims: dict) -> bool:
        return self.approver_group in (claims.get("cognito:groups") or [])

    @staticmethod
    def who(claims: dict) -> str:
        return principal(claims)


def load_config(ssm_client, name: str) -> dict:
    """SSM 파라미터(JSON) → 설정. 스택이 아직 만들지 않았으면 예외."""
    return json.loads(ssm_client.get_parameter(Name=name)["Parameter"]["Value"])
