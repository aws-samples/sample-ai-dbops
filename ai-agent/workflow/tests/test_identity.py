"""
승인자 신원 확인 (identity.py) 오프라인 시험. STS 호출은 fetch 인자로 대체한다.

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import identity  # noqa: E402
from identity import IdentityError, verify  # noqa: E402

ACCOUNT = "123456789012"
ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/dbops-operator/alice"


def _xml(arn: str = ARN, account: str = ACCOUNT) -> str:
    return (f"<GetCallerIdentityResponse><GetCallerIdentityResult><Arn>{arn}</Arn><UserId>AROA:alice</UserId>"
            f"<Account>{account}</Account></GetCallerIdentityResult></GetCallerIdentityResponse>")


def _presigned(expires: int = 60) -> str:
    """콘솔(server.py _identity_proof)과 같은 방식의 SigV4 쿼리 서명 URL (더미 자격 증명, 네트워크 호출 없음)."""
    creds = Credentials("AKIDEXAMPLE", "x", "tok")
    req = AWSRequest(method="GET", url="https://sts.us-east-1.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15")
    SigV4QueryAuth(creds, "sts", "us-east-1", expires=expires).add_auth(req)
    return req.url


def _ok_fetch(body: str = _xml()):
    calls = []

    def fetch(host, path):
        calls.append((host, path))
        return body
    return fetch, calls


def test_valid_proof_returns_sts_arn():
    fetch, calls = _ok_fetch()
    assert verify(_presigned(), ACCOUNT, [], fetch=fetch) == ARN
    assert calls[0][0] == "sts.us-east-1.amazonaws.com" and calls[0][1].startswith("/?Action=GetCallerIdentity")


def test_allowed_prefix_enforced():
    fetch, _ = _ok_fetch()
    assert verify(_presigned(), ACCOUNT, [f"arn:aws:sts::{ACCOUNT}:assumed-role/dbops-operator/"], fetch=fetch) == ARN
    with pytest.raises(IdentityError, match="권한이 없는"):
        verify(_presigned(), ACCOUNT, [f"arn:aws:sts::{ACCOUNT}:assumed-role/Admin/"], fetch=fetch)


def test_other_account_rejected():
    fetch, _ = _ok_fetch(_xml(account="999999999999"))
    with pytest.raises(IdentityError, match="다른 계정"):
        verify(_presigned(), ACCOUNT, [], fetch=fetch)


@pytest.mark.parametrize("url, why", [
    ("", "없습니다"),
    ("x" * 9000, "형식"),
    ("http://sts.us-east-1.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15", "https"),
    ("https://evil.example.com/?Action=GetCallerIdentity&Version=2011-06-15", "STS 엔드포인트"),
    ("https://sts.us-east-1.amazonaws.com.evil.com/?Action=GetCallerIdentity&Version=2011-06-15", "STS 엔드포인트"),
    ("https://sts.us-east-1.amazonaws.com/x?Action=GetCallerIdentity&Version=2011-06-15", "경로"),
    ("https://sts.us-east-1.amazonaws.com/?Action=AssumeRole&Version=2011-06-15", "GetCallerIdentity"),
])
def test_bad_urls_rejected_without_network(url, why):
    fetch, calls = _ok_fetch()
    with pytest.raises(IdentityError, match=why):
        verify(url, ACCOUNT, [], fetch=fetch)
    assert calls == []   # 검증에 실패한 URL 은 호출하지 않는다


def test_extra_param_and_duplicate_rejected():
    fetch, calls = _ok_fetch()
    with pytest.raises(IdentityError, match="허용하지 않는"):
        verify(_presigned() + "&RoleArn=x", ACCOUNT, [], fetch=fetch)
    with pytest.raises(IdentityError, match="중복"):
        verify(_presigned() + "&Action=GetCallerIdentity", ACCOUNT, [], fetch=fetch)
    assert calls == []


def test_expiry_limits():
    fetch, _ = _ok_fetch()
    with pytest.raises(IdentityError, match="유효 시간"):
        verify(_presigned(expires=3600), ACCOUNT, [], fetch=fetch)
    later = datetime.now(timezone.utc) + timedelta(minutes=10)
    with pytest.raises(IdentityError, match="서명 시각"):
        verify(_presigned(), ACCOUNT, [], now=later, fetch=fetch)


def test_sts_error_and_garbage():
    with pytest.raises(IdentityError, match="ARN"):
        verify(_presigned(), ACCOUNT, [], fetch=lambda h, p: "<Error/>")


def test_prefix_parse():
    assert identity.parse_prefixes(" a/ , ,b/ ") == ["a/", "b/"]
    assert identity.parse_prefixes("") == []
