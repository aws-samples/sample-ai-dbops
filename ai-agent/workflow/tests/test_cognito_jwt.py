"""
Cognito ID 토큰 검증(cognito_jwt.py)과 승인 Lambda 의 승인자 확인(approval._approver) 오프라인 시험.

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests
"""

import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cognito_jwt  # noqa: E402
from cognito_jwt import CognitoVerifier, TokenError, principal, rsa_sha256_verify  # noqa: E402
from jwt_testkit import RsaKey, b64, make_jwt  # noqa: E402

REGION = "us-east-1"
POOL = "us-east-1_AbCdEf123"
CLIENT = "1example23456789abcdefghij"
ISS = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
NOW = 1_800_000_000
KEY = RsaKey(seed=7)
OTHER = RsaKey(seed=11)

# Cognito JWT 의 token_use 클레임 값 (자격 증명이 아니다)
USE_ID = "id"
USE_ACCESS = "access"


def claims(**over) -> dict:
    c = {"sub": "a1b2c3d4-0000-1111-2222-333344445555", "iss": ISS, "aud": CLIENT, "token_use": USE_ID,
         "iat": NOW - 10, "exp": NOW + 3600, "email": "alice@example.com", "cognito:groups": ["dbops-approver"]}
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


class Jwks:
    def __init__(self, *keys):
        self.keys, self.calls = list(keys), 0

    def __call__(self, url):
        assert url == f"{ISS}/.well-known/jwks.json"
        self.calls += 1
        return {"keys": self.keys}


def verifier(jwks=None, now=NOW) -> CognitoVerifier:
    return CognitoVerifier(REGION, POOL, CLIENT, fetch=jwks or Jwks(KEY.jwk("k1")), clock=lambda: now)


def test_valid_token():
    c = verifier().verify(make_jwt(KEY, claims()), required_group="dbops-approver")
    assert c["email"] == "alice@example.com"
    assert principal(c) == "cognito:alice@example.com#a1b2c3d4"


@pytest.mark.parametrize("over, msg", [
    ({"iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Other"}, "발급자"),
    ({"aud": "otherclient"}, "앱 클라이언트"),
    ({"token_use": USE_ACCESS}, "ID 토큰"),
    ({"exp": NOW - 61}, "만료"),
    ({"iat": NOW + 120}, "미래"),
    ({"exp": None}, "exp"),
    ({"sub": ""}, "sub"),
])
def test_claim_checks(over, msg):
    with pytest.raises(TokenError, match=msg):
        verifier().verify(make_jwt(KEY, claims(**over)))


def test_group_required():
    with pytest.raises(TokenError, match="그룹"):
        verifier().verify(make_jwt(KEY, claims(**{"cognito:groups": ["viewer"]})), required_group="dbops-approver")
    with pytest.raises(TokenError, match="그룹"):
        verifier().verify(make_jwt(KEY, claims(**{"cognito:groups": None})), required_group="dbops-approver")


def test_wrong_key_and_tampering():
    with pytest.raises(TokenError, match="서명"):
        verifier().verify(make_jwt(OTHER, claims()))
    head, body, sig = make_jwt(KEY, claims()).split(".")
    forged = b64(b'{"sub":"x","iss":"%s","aud":"%s","token_use":"id","iat":1,"exp":9999999999,'
                 b'"cognito:groups":["dbops-approver"]}' % (ISS.encode(), CLIENT.encode()))
    with pytest.raises(TokenError, match="서명"):
        verifier().verify(f"{head}.{forged}.{sig}")


@pytest.mark.parametrize("alg", ["none", "HS256", "RS512"])
def test_only_rs256(alg):
    with pytest.raises(TokenError, match="RS256"):
        verifier().verify(make_jwt(KEY, claims(), alg=alg))


@pytest.mark.parametrize("token", ["", "a.b", "a.b.c.d", "x" * 9000, None, "@@.@@.@@"])
def test_malformed(token):
    with pytest.raises(TokenError):
        verifier().verify(token)


def test_unknown_kid_refetch_is_rate_limited():
    jwks = Jwks(KEY.jwk("k1"))
    t = {"now": NOW}
    v = CognitoVerifier(REGION, POOL, CLIENT, fetch=jwks, clock=lambda: t["now"])
    v.verify(make_jwt(KEY, claims()))
    assert jwks.calls == 1
    for _ in range(5):                     # 모르는 kid 가 계속 와도 1분 안에는 다시 받지 않는다
        with pytest.raises(TokenError, match="알 수 없는"):
            v.verify(make_jwt(KEY, claims(), kid="k2"))
    assert jwks.calls == 1
    jwks.keys.append(OTHER.jwk("k2"))      # 키 교체 후 1분이 지나면 다시 받아 새 키로 검증
    t["now"] += 61
    v.verify(make_jwt(OTHER, claims(iat=t["now"]), kid="k2"))
    assert jwks.calls == 2


def test_small_key_rejected():
    small = RsaKey(seed=3, bits=1024)
    v = verifier(Jwks(small.jwk("k1")))
    with pytest.raises(TokenError, match="서명"):
        v.verify(make_jwt(small, claims()))


def test_bad_config():
    with pytest.raises(ValueError):
        CognitoVerifier(REGION, "not-a-pool", CLIENT)
    with pytest.raises(ValueError):
        CognitoVerifier(REGION, POOL, "BAD CLIENT")


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl 없음")
def test_matches_openssl_signature(tmp_path):
    """시험용 서명기가 아닌 OpenSSL 서명도 같은 검증을 통과해야 한다 (구현이 스스로만 맞는 것 방지)."""
    keyf = tmp_path / "k.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(keyf), "2048"], check=True, capture_output=True)
    mod = subprocess.run(["openssl", "rsa", "-in", str(keyf), "-noout", "-modulus"], check=True,
                         capture_output=True, text=True).stdout.strip().split("=", 1)[1]
    msg = tmp_path / "m.txt"
    msg.write_bytes(b"header.payload")
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(keyf), str(msg)], check=True,
                         capture_output=True).stdout
    n = int(mod, 16)
    assert rsa_sha256_verify(n, 65537, b"header.payload", sig)
    assert not rsa_sha256_verify(n, 65537, b"header.payload!", sig)


# ── 승인 Lambda: 승인자 확인 경로 ──

@pytest.fixture
def approval(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setenv("APPROVAL_TABLE", "t")
    monkeypatch.setenv("JOURNAL_TABLE", "j")
    monkeypatch.setenv("ACCOUNT_ID", "123456789012")
    monkeypatch.setenv("DENIED_APPROVER_PREFIXES", "arn:aws:sts::123456789012:assumed-role/dbops-agent-console-web/")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", POOL)
    monkeypatch.setenv("COGNITO_CLIENT_ID", CLIENT)
    monkeypatch.delenv("COGNITO_APPROVER_GROUP", raising=False)
    import approval as mod
    mod = importlib.reload(mod)
    mod._cognito = verifier()
    return mod


def test_approval_accepts_cognito_approver(approval):
    assert approval._approver({"identity_token": make_jwt(KEY, claims())}) == "cognito:alice@example.com#a1b2c3d4"


def test_approval_rejects_non_approver_and_forged(approval):
    with pytest.raises(approval.IdentityError, match="그룹"):
        approval._approver({"identity_token": make_jwt(KEY, claims(**{"cognito:groups": ["viewer"]}))})
    with pytest.raises(approval.IdentityError, match="서명"):
        approval._approver({"identity_token": make_jwt(OTHER, claims())})


def test_approval_cognito_disabled(approval):
    approval._cognito = None
    with pytest.raises(approval.IdentityError, match="설정되지"):
        approval._approver({"identity_token": make_jwt(KEY, claims())})


def test_approval_denies_console_role_sts(approval, monkeypatch):
    arn = "arn:aws:sts::123456789012:assumed-role/dbops-agent-console-web/i-0abc"
    monkeypatch.setattr(approval, "verify", lambda *a, **k: arn)
    with pytest.raises(approval.IdentityError, match="승인할 수 없는"):
        approval._approver({"identity_proof": "https://sts.amazonaws.com/?x"})
    ok = "arn:aws:sts::123456789012:assumed-role/dbops-agent-operator/alice"
    monkeypatch.setattr(approval, "verify", lambda *a, **k: ok)
    assert approval._approver({"identity_proof": "https://sts.amazonaws.com/?x"}) == ok


def test_module_has_no_third_party_imports():
    """Lambda 패키지는 외부 의존성이 없다 (build.py). cognito_jwt 도 표준 라이브러리만 쓴다."""
    src = Path(cognito_jwt.__file__).read_text()
    imports = {line.split()[1].split(".")[0] for line in src.splitlines() if line.startswith(("import ", "from "))}
    assert imports <= {"base64", "hashlib", "hmac", "json", "re", "threading", "time", "urllib"}
    assert os.path.basename(cognito_jwt.__file__) == "cognito_jwt.py"
