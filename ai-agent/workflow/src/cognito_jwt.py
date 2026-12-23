"""
Cognito ID 토큰 검증 (웹 콘솔 로그인, 승인자 확인). 외부 라이브러리 없이 표준 라이브러리만 쓴다.

웹 콘솔(CloudFront → EC2)은 사용자를 Cognito 로 로그인시키고, 승인할 때 그 사용자의 ID 토큰을 승인 Lambda 로 넘긴다.
승인 Lambda 는 콘솔을 믿지 않고 이 모듈로 토큰을 직접 검증한다. 콘솔 서버(EC2)도 같은 모듈로 모든 요청을 검사한다.

검증 항목
  - 형식: header.payload.signature, alg=RS256 만 허용 (none·HS256 거부), kid 가 JWKS 에 있어야 함
  - 서명: RSASSA-PKCS1-v1_5 + SHA-256 (RFC 8017 8.2.2). JWKS 는 사용자 풀의 고정 URL 에서만 받는다
  - 클레임: iss = 이 사용자 풀, aud = 이 앱 클라이언트, token_use = id, exp·iat (허용 오차 60초)
  - 그룹: required_group 을 주면 cognito:groups 에 있어야 함
"""

import base64
import hashlib
import hmac
import json
import re
import threading
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPRedirectHandler, HTTPSHandler,
                            OpenerDirector, ProxyHandler, Request, UnknownHandler)

_POOL_RE = re.compile(r"^[a-z]{2}(-gov)?-[a-z]+-\d_[A-Za-z0-9]{1,55}$")
# SHA-256 DigestInfo DER 접두사 (RFC 8017 9.2 Note 1)
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
LEEWAY = 60
MAX_TOKEN = 8192
JWKS_TTL = 3600          # 키 목록 캐시 (초)
JWKS_MIN_REFRESH = 60    # 모르는 kid 가 와도 이 간격보다 자주 다시 받지 않는다


class TokenError(Exception):
    pass


def _b64url(s: str) -> bytes:
    if not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", s):
        raise TokenError("base64url 형식 오류")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _int(s: str) -> int:
    return int.from_bytes(_b64url(s), "big")


def rsa_sha256_verify(n: int, e: int, message: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 서명 검증. 공개 키 연산이라 비밀 값은 다루지 않는다."""
    k = (n.bit_length() + 7) // 8
    if k < 256 or len(signature) != k:     # 2048 비트 미만 키는 받지 않는다
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _SHA256_PREFIX + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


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


def _fetch_jwks(url: str) -> dict:
    with _open_https(Request(url, headers={"Accept": "application/json"}), timeout=5) as r:
        if r.status != 200:
            raise TokenError(f"JWKS 조회 실패 (HTTP {r.status})")
        return json.loads(r.read(65536))


class CognitoVerifier:
    """사용자 풀 하나, 앱 클라이언트 하나에 대한 ID 토큰 검증기. 여러 스레드에서 같이 써도 된다."""

    def __init__(self, region: str, user_pool_id: str, client_id: str, fetch=_fetch_jwks, clock=time.time):
        if not _POOL_RE.match(user_pool_id or "") or not re.fullmatch(r"[a-z0-9]{1,128}", client_id or ""):
            raise ValueError("user_pool_id / client_id 형식 오류")
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self.jwks_url = f"{self.issuer}/.well-known/jwks.json"
        self.client_id = client_id
        self._fetch, self._clock = fetch, clock
        self._keys: dict[str, tuple[int, int]] = {}
        self._fetched_at = 0.0
        self._lock = threading.Lock()

    def _key(self, kid: str) -> tuple[int, int]:
        with self._lock:
            now = self._clock()
            age = now - self._fetched_at
            # 처음, 캐시 만료, 또는 모르는 kid(키 교체)일 때만 다시 받는다. 모르는 kid 는 1분에 한 번까지
            if not self._keys or age > JWKS_TTL or (kid not in self._keys and age > JWKS_MIN_REFRESH):
                keys = {}
                for k in self._fetch(self.jwks_url).get("keys", []):
                    if k.get("kty") == "RSA" and k.get("kid") and k.get("alg", "RS256") == "RS256":
                        keys[k["kid"]] = (_int(k["n"]), _int(k["e"]))
                self._keys, self._fetched_at = keys, now
            if kid not in self._keys:
                raise TokenError("알 수 없는 서명 키")
            return self._keys[kid]

    def verify(self, token: str, required_group: str | None = None) -> dict:
        """ID 토큰 → 검증된 클레임. 실패하면 TokenError."""
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN:
            raise TokenError("토큰이 없거나 너무 깁니다")
        parts = token.split(".")
        if len(parts) != 3:
            raise TokenError("JWT 형식 오류")
        try:
            header = json.loads(_b64url(parts[0]))
            claims = json.loads(_b64url(parts[1]))
        except (ValueError, UnicodeDecodeError):
            raise TokenError("JWT 형식 오류") from None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise TokenError("JWT 형식 오류")
        if header.get("alg") != "RS256":
            raise TokenError("RS256 서명만 허용합니다")
        n, e = self._key(str(header.get("kid", "")))
        if not rsa_sha256_verify(n, e, f"{parts[0]}.{parts[1]}".encode("ascii"), _b64url(parts[2])):
            raise TokenError("서명이 맞지 않습니다")
        now = self._clock()
        if claims.get("iss") != self.issuer:
            raise TokenError("발급자가 다릅니다")
        if claims.get("token_use") != "id":
            raise TokenError("ID 토큰이 아닙니다")
        if claims.get("aud") != self.client_id:
            raise TokenError("앱 클라이언트가 다릅니다")
        exp, iat = claims.get("exp"), claims.get("iat")
        if not isinstance(exp, (int, float)) or not isinstance(iat, (int, float)):
            raise TokenError("exp / iat 가 없습니다")
        if now > exp + LEEWAY:
            raise TokenError("토큰이 만료되었습니다")
        if iat > now + LEEWAY:
            raise TokenError("발급 시각이 미래입니다")
        if not claims.get("sub"):
            raise TokenError("sub 가 없습니다")
        if required_group and required_group not in (claims.get("cognito:groups") or []):
            raise TokenError(f"'{required_group}' 그룹이 아닙니다")
        return claims


def principal(claims: dict) -> str:
    """Journal·승인 레코드에 남길 사용자 표기: cognito:<email>#<sub 앞 8자리>."""
    who = claims.get("email") or claims.get("cognito:username") or "unknown"
    return f"cognito:{who}#{str(claims.get('sub', ''))[:8]}"
