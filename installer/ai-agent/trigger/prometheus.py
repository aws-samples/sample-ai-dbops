"""서명 없는 Prometheus HTTP API 수집 소스 (콘솔 호스트 전용).

AMP 소스(trigger/amp.py)의 질의·검증·프레임 구성은 그대로 쓰고 두 가지만 바꾼다.
  1. 엔드포인트: AMP 워크스페이스 URL 대신 Prometheus 서버 주소를 받는다. 기본은
     루프백(127.0.0.1/localhost)만 허용한다 — 콘솔 호스트의 `dbops-metrics-forward`
     (kubectl port-forward)가 여는 주소다. 다른 호스트는 호출자가 명시적으로 허용해야 한다.
  2. 요청: SigV4 서명 헤더를 붙이지 않는다(자격증명 파생물이 임의 호스트로 나가지 않는다).

HTTP 전송은 표준 라이브러리(urllib)만 쓴다. 콘솔 호스트의 파이썬 환경에는 requests 가 없다.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from .amp import AmpConfigError, AmpSource, _DefaultCredentialSession

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


class _Response:
    def __init__(self, status: int, body: bytes):
        self.status_code = status
        self._body = body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self._body.decode("utf-8"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # 다른 호스트로 조용히 따라가지 않는다
        return None


class UrllibTransport:
    """requests 없이 GET 한 번. 4xx/5xx 도 응답 객체로 돌려준다(판정은 호출자)."""
    MAX_BYTES = 32 * 1024 * 1024

    def __init__(self):
        self._opener = urllib.request.build_opener(_NoRedirect)

    def request(self, method: str, url: str, headers: dict, timeout: float) -> _Response:
        if urlsplit(url).scheme not in ("http", "https"):
            raise AmpConfigError("only http/https endpoints are allowed")
        req = urllib.request.Request(url, headers=dict(headers or {}), method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                body = resp.read(self.MAX_BYTES + 1)
                status = resp.status
        except urllib.error.HTTPError as exc:
            body = exc.read(4096) if exc.fp is not None else b""
            status = exc.code
        if len(body) > self.MAX_BYTES:
            raise AmpConfigError("metrics response exceeds the bounded size; narrow the selectors")
        return _Response(status, body)


class StdlibAwsSession(_DefaultCredentialSession):
    """AMP 소스에 넘기는 세션: 자격증명은 boto3 기본 체인, HTTP 는 urllib (requests 불필요)."""

    def __init__(self) -> None:
        super().__init__()
        self._transport = UrllibTransport()

    def request(self, method: str, url: str, headers: dict, timeout: float) -> _Response:
        return self._transport.request(method, url, headers, timeout)


class PrometheusSource(AmpSource):
    """Prometheus 서버(서명 없음)에서 트리거 판정용 프레임을 읽는다."""

    def __init__(self, endpoint: str, region: str, *, allow_remote: bool = False,
                 transport: Any = None, **kwargs: Any) -> None:
        self._allow_remote = bool(allow_remote)
        super().__init__(self._checked_endpoint(endpoint, self._allow_remote), region, **kwargs)
        self._requester = transport if transport is not None else UrllibTransport()

    @staticmethod
    def _checked_endpoint(endpoint: Any, allow_remote: bool) -> str:
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise AmpConfigError("endpoint must be a non-empty string")
        parts = urlsplit(endpoint.strip().rstrip("/"))
        if parts.scheme not in ("http", "https"):
            raise AmpConfigError(f"endpoint must use http or https: {endpoint!r}")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise AmpConfigError(f"endpoint must not carry userinfo/query/fragment: {endpoint!r}")
        host = (parts.hostname or "").lower()
        if not host:
            raise AmpConfigError(f"endpoint has no host: {endpoint!r}")
        if host not in LOOPBACK_HOSTS and not allow_remote:
            raise AmpConfigError(
                f"endpoint host {host!r} is not a loopback address; the unsigned Prometheus source "
                "only reads the host's local metrics forward unless explicitly allowed")
        netloc = f"[{host}]" if ":" in host else host
        if parts.port is not None:
            netloc += f":{parts.port}"
        return f"{parts.scheme}://{netloc}{parts.path}"

    @staticmethod
    def _validate_endpoint(endpoint: Any, region: str) -> str:
        # __init__ 이 이미 검증·정규화한 값을 넘긴다. AMP 호스트 제약은 적용하지 않는다.
        return endpoint

    def _request_headers(self, url: str) -> dict:
        return {}
