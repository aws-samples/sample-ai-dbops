"""
제어 요청(control plane) 제외 규칙 — 조사 근거가 되면 안 되는 오퍼레이션을 도구 결과에서 뺀다 (표준 라이브러리만).

예제 서비스는 장애 주입을 켜고 끄는 제어 API 를 업무 API 와 같은 프로세스에 둔다 (GET /chaos,
POST /chaos/<name>, DELETE /chaos/<name>). 이 요청도 계측되므로 그대로 두면 오퍼레이션 목록과 trace 에 나타나고,
조사하는 모델이 "주입 엔드포인트가 호출됐다"는 사실을 원인의 근거로 삼을 수 있다. 그런 근거는 실제 장애에는 없다.

설정: 환경변수 APPSIGNALS_EXCLUDED_OPERATION_PATHS — URL 경로 접두사를 쉼표로 구분한다.
  - 없거나 비어 있으면 기본값 "/chaos" (예제 서비스의 제어 경로뿐이다).
  - "none" 이면 아무것도 빼지 않는다.
  - 값은 "/" 로 시작하고 영문·숫자와 . _ - / 만 쓴다 (X-Ray 필터식의 따옴표 안에 그대로 들어간다). 접두사 하나는
    64자까지, 모두 8개까지다. "/" 하나만은 받지 않는다 (모든 요청이 빠진다). 끝의 "/" 와 겹친 "/" 는 정리한다.

판정: 글에서 경로를 찾아 접두사와 같거나 접두사 + "/" 로 시작하면 제외 대상이다. 경로는 URL 의 호스트 뒤,
"host:port" 뒤, 또는 낱말의 맨 앞에서 시작하는 "/…" 이다. 경로 맨 앞에서만 맞춘다 ("/api/chaos", "/chaos-monkey"
는 대상이 아니다). 대소문자는 가리지 않고 퍼센트 인코딩은 풀어서 본다 (라우터가 그렇게 받아 주는 프레임워크가 있다).
  "GET /chaos", "POST /chaos/:name", "DELETE /chaos/<name>", "request handler - /chaos/:name",
  "http://host:8080/chaos/x?duration=600" → 제외 대상

제외 사실은 결과에 건수로도 남기지 않는다 (건수만으로도 "제어 요청이 있었다"가 드러난다).
"""

from __future__ import annotations

import re
from typing import Any, Iterable
from urllib.parse import unquote

ENV_EXCLUDED_OPERATION_PATHS = "APPSIGNALS_EXCLUDED_OPERATION_PATHS"
DEFAULT_EXCLUDED_PATHS = ("/chaos",)
DISABLED = "none"
MAX_PREFIXES = 8
MAX_PREFIX_CHARS = 64
MASK = "<excluded-operation>"

# Application Signals 의 오퍼레이션 이름은 "<HTTP 메서드> <라우트>" 다 (annotation aws.local.operation)
OPERATION_ANNOTATION = "aws.local.operation"
HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")

_PREFIX = re.compile(r"(?:/[A-Za-z0-9._-]+)+")
_TOKEN = re.compile(r"[^\s\"'\\]+")          # 공백·따옴표·역슬래시로 끊긴 조각 (JSON 문자열 안팎 모두)
_SEGMENT_CHAR = re.compile(r"[A-Za-z0-9_.~%-]")
_SLASHES = re.compile(r"/{2,}")
_HOST_PORT = re.compile(r":\d{1,5}$")
_TRAILING = ".,;:!?"                          # 문장 끝 부호 (경로의 일부로 보지 않는다)


class ExclusionConfigError(ValueError):
    """APPSIGNALS_EXCLUDED_OPERATION_PATHS 값이 잘못됨. 서버를 시작하지 않는다."""


def _path_starts(token: str):
    """조각 안에서 URL 경로가 시작할 수 있는 위치들.

    scheme://host 뒤의 첫 '/', "host:port" 바로 뒤의 '/', 조각 맨 앞이나 경로 글자가 아닌 것(괄호, '=' 등) 뒤의 '/'.
    경로 중간의 '/' ("/api/chaos" 의 두 번째)와 쿼리 문자열 안의 '/' ("?next=/chaos")는 시작이 아니다.
    """
    token = re.split(r"[?#]", token, maxsplit=1)[0]
    scheme = token.find("://")
    after_host = token.find("/", scheme + 3) if scheme >= 0 else -1
    index = token.find("/")
    while index >= 0:
        if scheme >= 0 and index < scheme + 3:
            pass                                    # scheme 의 '//' 자체
        elif index == after_host or index == 0:
            yield index
        elif token[index - 1] != "/" and (not _SEGMENT_CHAR.match(token[index - 1])
                                          or _HOST_PORT.search(token[:index])):
            yield index
        index = token.find("/", index + 1)


class OperationExclusion:
    """제외할 경로 접두사 목록과 그 판정. 비어 있으면(bool 이 False) 아무것도 빼지 않는다."""

    def __init__(self, prefixes: Iterable[str] = DEFAULT_EXCLUDED_PATHS):
        values: list[str] = []
        for raw in prefixes:
            value = _SLASHES.sub("/", str(raw).strip()).rstrip("/")
            if not _PREFIX.fullmatch(value) or len(value) > MAX_PREFIX_CHARS:
                raise ExclusionConfigError(
                    f"{ENV_EXCLUDED_OPERATION_PATHS}: invalid path prefix {str(raw)[:80]!r} (expected for example "
                    "/chaos: starts with '/', letters, digits and . _ - / only)")
            if value not in values:
                values.append(value)
        if len(values) > MAX_PREFIXES:
            raise ExclusionConfigError(f"{ENV_EXCLUDED_OPERATION_PATHS}: at most {MAX_PREFIXES} path prefixes")
        self.prefixes = tuple(values)
        self._lowered = tuple(value.lower() for value in values)

    @classmethod
    def from_setting(cls, raw: str | None) -> "OperationExclusion":
        """환경변수 값 → 규칙. 없거나 비어 있으면 기본값, 'none' 이면 제외 없음. 잘못된 값은 ExclusionConfigError."""
        text = (raw or "").strip()
        if not text:
            return cls()
        if text.lower() == DISABLED:
            return cls(())
        return cls(item for item in text.split(",") if item.strip())

    def __bool__(self) -> bool:
        return bool(self.prefixes)

    def setting(self) -> str:
        """시작 로그에 남기는 값."""
        return ",".join(self.prefixes) or DISABLED

    # ── 판정 ──
    def path_excluded(self, path: str) -> bool:
        """URL 경로(쿼리·fragment 가 붙어 있어도 된다)가 제외 접두사로 시작하는가."""
        if not self._lowered:
            return False
        cleaned = _SLASHES.sub("/", unquote(re.split(r"[?#]", path, maxsplit=1)[0])).lower()
        for prefix in self._lowered:
            if cleaned.startswith(prefix) and not _SEGMENT_CHAR.match(cleaned[len(prefix):len(prefix) + 1]):
                return True
        return False

    def _token_excluded(self, token: str) -> int:
        """조각 안의 경로가 제외 대상이면 그 경로가 시작하는 위치, 아니면 -1."""
        for start in _path_starts(token):
            if self.path_excluded(token[start:].rstrip(_TRAILING)):
                return start
        return -1

    def matches(self, text: Any) -> bool:
        """글 어딘가에 제외 대상 경로가 있는가 (오퍼레이션 이름, URL, 구간 이름, JSON 글)."""
        if not self._lowered or not isinstance(text, str) or "/" not in text:
            return False
        if "%" not in text:   # 빠른 길: 인코딩되지 않은 글에 접두사 글자가 없으면 볼 것이 없다
            lowered = text.lower()
            if not any(prefix in lowered for prefix in self._lowered):
                return False
        return any(self._token_excluded(match.group(0)) >= 0 for match in _TOKEN.finditer(text))

    def mask(self, text: str) -> tuple[str, int]:
        """글에 남은 제외 대상 경로를 MASK 로 바꾼다 → (바꾼 글, 바꾼 수). 마지막 방어선이다."""
        if not self.matches(text):
            return text, 0
        count = 0

        def replace(match: re.Match) -> str:
            nonlocal count
            token = match.group(0)
            start = self._token_excluded(token)
            if start < 0:
                return token
            count += 1
            return token[:start] + MASK

        return _TOKEN.sub(replace, text), count

    # ── X-Ray 필터식 ──
    def filter_clauses(self) -> list[str]:
        """GetTraceSummaries 필터식에 AND 로 덧붙이는 조건.

        X-Ray 필터식에는 "포함하지 않음"(CONTAINS / BEGINSWITH 의 부정)이 문서에 없다. 문서에 있는 연산자만 써서,
        오퍼레이션 이름이 정확히 "<메서드> <접두사>" 인 trace 를 뺀다 (상태 조회 GET /chaos 가 제어 요청의 대부분이다).
        라우트 변수가 붙은 이름("POST /chaos/:name", "DELETE /chaos/<name>")은 필터식으로 빼지 못하고 결과를 다듬을 때
        뺀다 — 결과에서 빠지는 것은 같고, 그런 trace 가 훑는 한도(SCAN_LIMIT)를 조금 쓴다는 차이만 있다.
        """
        return [f'annotation[{OPERATION_ANNOTATION}] != "{method} {prefix}"'
                for prefix in self.prefixes for method in HTTP_METHODS]
