"""
승인자 신원 확인 (FR-APR-02/06, 요구사항 5.11.1 "승인자는 sts:GetCallerIdentity 결과로 기록").

Lambda 호출 이벤트에는 호출한 IAM 주체가 들어 있지 않다. 그래서 콘솔이 자기 자격 증명으로 서명한
sts:GetCallerIdentity presigned URL(유효 60초)을 보내고, 승인 Lambda 가 그 URL 을 직접 호출해
STS 가 돌려준 ARN 을 승인자로 기록한다 (aws-iam-authenticator, Vault AWS auth 와 같은 방식).
콘솔이 보낸 approver 문자열은 쓰지 않는다.

URL 검증
  - https, 호스트는 STS 공용·리전 엔드포인트만 (임의 호스트 호출 방지)
  - 쿼리는 Action=GetCallerIdentity, Version=2011-06-15 와 SigV4 서명 파라미터만
  - X-Amz-Expires ≤ 300초, X-Amz-Date 가 현재 ±5분 안
  - 리다이렉트를 따라가지 않는다 (http.client 직접 사용)
결과 ARN 검증
  - 이 계정 주체여야 한다
  - ALLOWED_APPROVER_PREFIXES(쉼표 구분 ARN 접두사)가 있으면 그중 하나로 시작해야 한다
"""

import http.client
import re
import ssl
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

_HOST_RE = re.compile(r"^sts(\.[a-z]{2}(-gov)?-[a-z]+-\d)?\.amazonaws\.com$")
_SIGV4_KEYS = {"X-Amz-Algorithm", "X-Amz-Credential", "X-Amz-Date", "X-Amz-Expires", "X-Amz-SignedHeaders",
               "X-Amz-Signature", "X-Amz-Security-Token"}
_ARN_RE = re.compile(r"<Arn>([^<]{1,512})</Arn>")
_ACCOUNT_RE = re.compile(r"<Account>(\d{12})</Account>")
MAX_EXPIRES = 300
CLOCK_SKEW = timedelta(minutes=5)


class IdentityError(Exception):
    pass


def _validate_url(url: str, now: datetime) -> tuple[str, str]:
    """→ (host, path?query). 형식이 어긋나면 IdentityError."""
    if not url:
        raise IdentityError("identity_proof 가 없습니다")
    if not isinstance(url, str) or len(url) > 8192:
        raise IdentityError("identity_proof 형식 오류")
    u = urlsplit(url)
    if u.scheme != "https" or u.port not in (None, 443) or u.username or u.password or u.fragment:
        raise IdentityError("identity_proof 는 https STS URL 이어야 합니다")
    host = (u.hostname or "").lower()
    if not _HOST_RE.match(host):
        raise IdentityError(f"STS 엔드포인트가 아닙니다: {host}")
    if u.path not in ("", "/"):
        raise IdentityError("STS 경로가 아닙니다")
    q = parse_qs(u.query, keep_blank_values=True, strict_parsing=True)
    if any(len(v) != 1 for v in q.values()):
        raise IdentityError("중복된 쿼리 파라미터")
    q = {k: v[0] for k, v in q.items()}
    if q.get("Action") != "GetCallerIdentity" or q.get("Version") != "2011-06-15":
        raise IdentityError("GetCallerIdentity 요청이 아닙니다")
    extra = set(q) - _SIGV4_KEYS - {"Action", "Version"}
    if extra:
        raise IdentityError(f"허용하지 않는 파라미터: {sorted(extra)}")
    if q.get("X-Amz-Algorithm") != "AWS4-HMAC-SHA256" or not q.get("X-Amz-Signature"):
        raise IdentityError("SigV4 서명이 없습니다")
    try:
        expires = int(q.get("X-Amz-Expires", ""))
        signed_at = datetime.strptime(q.get("X-Amz-Date", ""), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise IdentityError("X-Amz-Expires / X-Amz-Date 형식 오류") from None
    if not 0 < expires <= MAX_EXPIRES:
        raise IdentityError(f"유효 시간은 {MAX_EXPIRES}초 이하여야 합니다")
    if abs(now - signed_at) > CLOCK_SKEW:
        raise IdentityError("서명 시각이 현재와 5분 이상 차이납니다")
    return host, "/?" + u.query


def _call_sts(host: str, path: str, context: ssl.SSLContext | None = None) -> str:
    conn = http.client.HTTPSConnection(host, timeout=5, context=context or ssl.create_default_context())
    try:
        conn.request("GET", path, headers={"Accept": "application/xml"})
        resp = conn.getresponse()
        body = resp.read(65536).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException) as e:
        raise IdentityError(f"STS 호출 실패: {type(e).__name__}") from None
    finally:
        conn.close()
    if resp.status != 200:
        raise IdentityError(f"STS 가 신원 확인을 거부했습니다 (HTTP {resp.status})")
    return body


def verify(url: str, account_id: str, allowed_prefixes: list[str], now: datetime | None = None,
           fetch=_call_sts) -> str:
    """presigned GetCallerIdentity URL → 검증된 호출자 ARN."""
    host, path = _validate_url(url, now or datetime.now(timezone.utc))
    body = fetch(host, path)
    arn, acct = _ARN_RE.search(body), _ACCOUNT_RE.search(body)
    if not arn or not acct:
        raise IdentityError("STS 응답에서 ARN 을 찾지 못했습니다")
    arn, acct = arn.group(1), acct.group(1)
    if acct != account_id:
        raise IdentityError(f"다른 계정 주체입니다 ({acct})")
    if allowed_prefixes and not any(arn.startswith(p) for p in allowed_prefixes):
        raise IdentityError(f"승인 권한이 없는 주체입니다: {arn}")
    return arn


def parse_prefixes(value: str) -> list[str]:
    return [p.strip() for p in (value or "").split(",") if p.strip()]
