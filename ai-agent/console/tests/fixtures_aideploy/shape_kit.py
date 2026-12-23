"""
AI 스택 배포(aideploy) 시험이 쓰는 "커밋하면 안 되는 모양" 검사. 실제 계정에서 가져온 값은 없다.

계정 ID, 계정이 들어간 ARN, 사설 주소, DB·캐시 호스트 이름, 액세스 키, 개인 키, 토큰의 모양을 여기서 정의한다.
"""

import ipaddress
import re

PLACEHOLDER_ACCOUNTS = frozenset({"111122223333", "123456789012", "000000000000"})
_HOST = r"\.{}\.amazonaws\.com"

# 12자리 숫자는 더 긴 토큰의 일부가 아닐 때만 계정 ID 로 본다. 이름에 '-' 로 붙은 12자리는 따로 센다 (버킷 이름)
ACCOUNT_RE = re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])")
ACCOUNT_IN_NAME_RE = re.compile(r"(?<=-)\d{12}(?![0-9A-Za-z])")
LOOSE_ACCOUNT_RE = re.compile(r"(?<![0-9A-Za-z])\d{12}(?![0-9A-Za-z])")
ARN_RE = re.compile(r"arn:aws:[a-z0-9-]+:[a-z0-9-]*:\d{12}")
PRIVATE_IP_RE = re.compile(r"(?<![0-9.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?!\.?\d)")
RDS_HOST_RE = re.compile(_HOST.format("rds"))
CACHE_HOST_RE = re.compile(_HOST.format("cache"))
ACCESS_KEY_RE = re.compile(r"(?<![0-9A-Za-z])(?:AK" + r"IA|AS" + r"IA)[0-9A-Z]{16}(?![0-9A-Za-z])")
PRIVATE_KEY_RE = re.compile(r"BEGIN [A-Z ]*PRIVATE " + "KEY")
TOKEN_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
SIGNED_QUERY_RE = re.compile(r"(?i)(X-Amz-(?:Signature|Security-Token|Credential)=)[^&\s\"']+")
# 공개 페이지가 거부하는 모양 가운데 위에 없는 것: 사설 주소를 '-' 로 이어 쓴 노드 이름, 공인 IPv4
PRIVATE_DNS_RE = re.compile(r"(?<![A-Za-z0-9])ip-(?:\d{1,3}-){3}\d{1,3}(?![0-9])")
IPV4_RE = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_EXAMPLE_IPV4_PREFIXES = ("192.0.2.", "198.51.100.", "203.0.113.")       # 문서용 대역 (RFC 5737)
_HARMLESS_IPV4 = frozenset({str(ipaddress.IPv4Address(0)), "127.0.0.1", "255.255.255.255"})   # 0.0.0.0 · 루프백 · 브로드캐스트

IDENTIFIER_PATTERNS = (("account_id", ACCOUNT_RE), ("account_in_name", ACCOUNT_IN_NAME_RE), ("arn_with_account", ARN_RE),
                       ("private_ipv4", PRIVATE_IP_RE), ("rds_host", RDS_HOST_RE), ("cache_host", CACHE_HOST_RE),
                       ("access_key", ACCESS_KEY_RE), ("private_key", PRIVATE_KEY_RE))
CREDENTIAL_PATTERNS = (ACCESS_KEY_RE, PRIVATE_KEY_RE, TOKEN_RE, SIGNED_QUERY_RE)


def find_identifiers(text: str) -> list[tuple[str, str]]:
    """(종류, 일치 문자열). 자리표시자 계정의 맨 12자리는 허용한다. ARN 안에서는 자리표시자도 허용하지 않는다."""
    out = []
    for kind, pattern in IDENTIFIER_PATTERNS:
        for match in pattern.finditer(text):
            if kind in ("account_id", "account_in_name") and match.group(0) in PLACEHOLDER_ACCOUNTS:
                continue
            out.append((kind, match.group(0)))
    return out


def public_shapes(text: str) -> list[tuple[str, str]]:
    """노드 이름과 공인 IPv4 (사설 IPv4 는 find_identifiers 가 센다). 버전 문자열 1.2.3.400 은 주소가 아니다."""
    out = [("private_dns", match.group(0)) for match in PRIVATE_DNS_RE.finditer(text)]
    for match in IPV4_RE.finditer(text):
        value = match.group(0)
        if all(int(part) <= 255 for part in value.split(".")) and value not in _HARMLESS_IPV4 \
                and not value.startswith(_EXAMPLE_IPV4_PREFIXES) and not PRIVATE_IP_RE.fullmatch(value):
            out.append(("ipv4", value))
    return out

