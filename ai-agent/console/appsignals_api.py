"""
콘솔 BFF 의 Application Signals 읽기 전용 조회 ("애플리케이션 (Application Signals)" 화면).

  - overview  : 서비스 목록 + 골든 지표(요청 수, p99, 5xx, 4xx) + SLO 요약
  - service   : 한 서비스의 오퍼레이션, 의존성(호출 대상), 호출자, SLO
  - health    : 워크플로의 애플리케이션 Health Check 6개를 지금 시점에 CloudWatch 원본으로 판정
  - slos      : SLO 목록과 예산 상태
  - traces    : X-Ray 에 저장된(샘플링된) 트레이스 요약
  - trace     : 트레이스 한 건의 구간 목록 (waterfall 용)

원칙
  - 범위: environment 가 "eks:<cluster>/" 로 시작하는 서비스만 보여 주고 연다. 트레이스 목록은 그 environment 로
    서버에서 필터식을 만들고, 한 건 조회는 그 environment annotation 을 가진 구간이 있을 때만 돌려준다
  - 브라우저가 보낸 필터 문장은 AWS 로 가지 않는다. 서비스 이름·시간 범위·필터 종류는 route 가 허용 값으로 검증한다
  - 응답은 허용한 필드만으로 만든다 (AWS 문서를 그대로 넘기지 않는다). 그 뒤 모든 문자열에 _scrub() 을 적용한다:
    계정 ID → <account>, ARN → 마지막 조각, RDS·ElastiCache 호스트 이름 → 첫 이름, 사설 IPv4 → <ip>,
    노드 이름(ip-<주소를 - 로 이은 것>) → <node>
  - 수집되지 않은 값은 0 이 아니라 None 이다 (화면은 "수집 없음")
  - AWS 실패는 "<Operation>: <ErrorCode>" 만 남긴다 (botocore 문장에는 ARN 이 들어 있다)
  - 한 부분의 실패가 다른 부분을 지우지 않는다: 실패한 부분은 errors[] 에 적고 나머지는 그대로 돌려준다
  - 제어 요청은 보여 주지 않는다. 예제 서비스의 장애 주입 스위치(GET /chaos, POST·DELETE /chaos/<name>)로 간 요청도
    계측되지만 장애의 근거가 아니다. 오퍼레이션 표, 의존성·호출자 행, 트레이스 목록(건수 포함), 트레이스 한 건에서
    뺀다. 뺀 수는 응답에 남기지 않는다. 제외 경로는 에이전트 도구(appsignals-mcp/operation_filter.py)와 같은 규칙이고
    같은 환경변수 APPSIGNALS_EXCLUDED_OPERATION_PATHS 로 정한다 (없으면 /chaos, none 이면 빼지 않음).
    서비스 단위 지표(overview 의 요청 수·p99·5xx, health)는 Application Signals 가 모든 요청을 합친 값이라 빼지 못한다

표준 라이브러리와 boto3 만 쓴다. 같은 폴더의 다른 모듈을 이름으로 import 하지 않는다.
생성자는 AWS 를 부르지 않고 파일도 열지 않는다 (클라이언트·서비스 목록 파일은 처음 요청할 때).
"""

import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

from botocore.config import Config

NAMESPACE = "ApplicationSignals"
CACHE_S = 20
HEALTH_CACHE_S = 10
LIST_HOURS = 3                 # ListServices 조회 범위 (설치 콘솔의 서비스 목록과 같음)
MAX_SERVICES = 20
MAX_OPERATIONS = 40
MAX_DEPENDENCIES = 60
MAX_TRACES = 50
# 트레이스 요약 훑기. GetTraceSummaries 는 결과가 없어도 구간을 나눠 빈 페이지 + NextToken 을 돌려준다
# (트레이스 0건인 계정에서 180분 = 4쪽). 그래서 쪽수를 3으로 묶으면 긴 구간은 늘 덜 훑은 채 끝난다.
# 구간을 15분 조각으로 나눠 최근 조각부터 훑고, 호출 수·건수·시간 상한에 닿으면 멈춘다 (scan_complete=false).
# 덜 훑었을 때 빠지는 쪽은 언제나 오래된 쪽이다.
TRACE_SLICE_MINUTES = 15
TRACE_CALLS = 30
TRACE_SCAN_LIMIT = 1000
TRACE_SCAN_SECONDS = 8.0
MAX_SPANS = 400
TEXT_LIMIT = 300               # SQL·예외 문장 상한
HEALTH_POINT_MINUTES = 30      # 실시간 상태의 미니 그래프 범위(분)
HEALTH_STALE_S = 600           # healthcheck.CW_STALE_SECONDS 와 같은 값
TRACE_FILTERS = ("all", "fault", "error", "slow")
SIGNAL_CHECKS = ("HC-APP-LATENCY-P99", "HC-APP-FAULT-RATE", "HC-APP-FAULT")
NOTE_SAMPLED = "트레이스는 샘플링되어 저장됩니다. 트레이스 수는 요청 수가 아닙니다."
NOTE_P99 = "p99 는 조회 구간 안 구간별 p99 중 가장 큰 값입니다."
NOTE_FAULT_RATE = "5xx 비율 = 5xx 합계 ÷ 요청 수 × 100 (조회 구간 전체)."

SERVICE_RE = re.compile(r"^[A-Za-z0-9._-]{1,63}$")
TRACE_RE = re.compile(r"^1-[0-9a-f]{8}-[0-9a-f]{24}$")
_ENV_RE = re.compile(r"^eks:[A-Za-z0-9_-]{1,100}/[A-Za-z0-9._-]{1,63}$")
_CODE_RE = re.compile(r"^[A-Za-z0-9._]{1,80}$")
# /chaos 는 제어 요청 제외를 끈 배포(none)에서만 목록에 남는다. 그때도 맨 뒤에 둔다
_PROBE_RE = re.compile(r"(^|\s)/(health|healthz|ready|readyz|live|livez|ping|status)(/|\s|$)|(^|\s)/chaos", re.I)
_SKIP_OPERATIONS = {"UnmappedOperation", "InternalOperation", "UnknownOperation"}
_CACHE_ENGINES = {"redis", "valkey", "memcached", "elasticache"}
_DB_ENGINES = {"mysql", "mariadb", "aurora-mysql", "postgresql", "postgres", "aurora-postgresql", "mssql", "sqlserver",
               "microsoft.sql_server", "oracle", "db2", "dynamodb", "mongodb", "cassandra"}
_ENV_ANNOTATIONS = ("aws.local.environment", "aws_local_environment")

# 제어 요청 제외 (appsignals-mcp/operation_filter.py 와 같은 규칙. 이 모듈은 다른 폴더를 import 하지 않으므로 식을 옮겨
# 두고, 시험이 두 구현의 판정·필터식 조건이 같은지 대조한다)
EXCLUDED_PATHS_ENV = "APPSIGNALS_EXCLUDED_OPERATION_PATHS"
DEFAULT_EXCLUDED_PATHS = ("/chaos",)
MAX_EXCLUDED_PATHS = 8
CONTROL_LIST_MARGIN = 10       # 목록 API 에서 제어 오퍼레이션이 차지할 수 있는 자리만큼 더 받는다
_HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
_PATH_PREFIX_RE = re.compile(r"(?:/[A-Za-z0-9._-]+)+")
_WORD_RE = re.compile(r"[^\s\"'\\]+")
_SEGMENT_CHAR_RE = re.compile(r"[A-Za-z0-9_.~%-]")
_HOST_PORT_RE = re.compile(r":\d{1,5}$")
_SLASHES_RE = re.compile(r"/{2,}")

# _scrub 규칙
_ARN_RE = re.compile(r"arn:aws[a-z0-9-]*:[^\s\"'<>|,;()\[\]{}]*")
_ACCOUNT_RE = re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])")
# 호스트 이름은 대소문자를 가리지 않는다 (트레이스의 예외 문장·구간 이름에는 대문자로도 온다)
_DATA_HOST_RE = re.compile(r"(?<![A-Za-z0-9.-])((?:[A-Za-z0-9-]+\.)+)(rds|cache)\.amazonaws\.com(?:\.cn)?(?![A-Za-z0-9-])",
                           re.IGNORECASE)
_AWS_HOST_RE = re.compile(r"(?<![A-Za-z0-9.-])((?:[A-Za-z0-9-]+\.)+)amazonaws\.com(?:\.cn)?(?![A-Za-z0-9-])", re.IGNORECASE)
_PRIVATE_IP_RE = re.compile(r"(?<![0-9.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![0-9]|\.[0-9])")
# EKS 노드·Pod 의 내부 호스트 이름: ip-<사설 주소를 '-' 로 이은 것>[.<region>.compute.internal]. 이름 안에 주소가 그대로 있다
_NODE_NAME_RE = re.compile(r"(?<![A-Za-z0-9])ip-(?:\d{1,3}-){3}\d{1,3}(?![0-9])", re.IGNORECASE)
_CACHE_ROLE_LABELS = {"clustercfg", "master", "replica"}


def parse_excluded_paths(raw) -> tuple:
    """APPSIGNALS_EXCLUDED_OPERATION_PATHS 값 → 경로 접두사 튜플. 없거나 비어 있으면 기본값, 'none' 이면 빈 튜플.

    형식이 틀린 값이면 기본값을 쓴다 (콘솔 시작은 이 화면 때문에 실패하지 않는다. 제외를 끈 채로 뜨지도 않는다).
    """
    text = str(raw or "").strip()
    if not text:
        return DEFAULT_EXCLUDED_PATHS
    if text.lower() == "none":
        return ()
    values = []
    for item in text.split(","):
        if not item.strip():
            continue
        value = _SLASHES_RE.sub("/", item.strip()).rstrip("/")
        if not _PATH_PREFIX_RE.fullmatch(value) or len(value) > 64:
            return DEFAULT_EXCLUDED_PATHS
        if value not in values:
            values.append(value)
    return tuple(values) if 0 < len(values) <= MAX_EXCLUDED_PATHS else DEFAULT_EXCLUDED_PATHS


def _path_starts(word: str):
    """낱말 안에서 URL 경로가 시작할 수 있는 위치: scheme://host 뒤, host:port 뒤, 맨 앞이나 경로 글자가 아닌 것 뒤의 '/'."""
    word = re.split(r"[?#]", word, maxsplit=1)[0]
    scheme = word.find("://")
    after_host = word.find("/", scheme + 3) if scheme >= 0 else -1
    index = word.find("/")
    while index >= 0:
        if scheme >= 0 and index < scheme + 3:
            pass
        elif index == after_host or index == 0:
            yield index
        elif word[index - 1] != "/" and (not _SEGMENT_CHAR_RE.match(word[index - 1]) or _HOST_PORT_RE.search(word[:index])):
            yield index
        index = word.find("/", index + 1)


def is_control_path(path: str, prefixes) -> bool:
    """URL 경로가 제외 접두사와 같거나 '접두사/' 로 시작하는가 (대소문자 무시, 퍼센트 인코딩은 풀어서)."""
    cleaned = _SLASHES_RE.sub("/", unquote(re.split(r"[?#]", path, maxsplit=1)[0])).lower()
    for prefix in prefixes:
        prefix = prefix.lower()
        if cleaned.startswith(prefix) and not _SEGMENT_CHAR_RE.match(cleaned[len(prefix):len(prefix) + 1]):
            return True
    return False


def mentions_control(text, prefixes) -> bool:
    """글(오퍼레이션 이름, URL, 구간 이름, JSON 글) 어딘가에 제어 요청의 경로가 있는가."""
    if not prefixes or not isinstance(text, str) or "/" not in text:
        return False
    if "%" not in text:
        lowered = text.lower()
        if not any(prefix.lower() in lowered for prefix in prefixes):
            return False
    for match in _WORD_RE.finditer(text):
        word = match.group(0)
        if any(is_control_path(word[start:].rstrip(".,;:!?"), prefixes) for start in _path_starts(word)):
            return True
    return False


def control_filter_clauses(prefixes) -> list:
    """X-Ray 필터식에 AND 로 덧붙이는 조건. 필터식에는 '포함하지 않음'이 없어 정확한 오퍼레이션 이름만 뺀다
    (상태 조회 GET /chaos 가 제어 요청의 대부분). 나머지는 돌아온 요약을 다시 걸러 뺀다."""
    return [f'annotation[aws.local.operation] != "{method} {prefix}"' for prefix in prefixes for method in _HTTP_METHODS]


class AwsError(Exception):
    """AWS 호출 실패. text 는 '<Operation>: <ErrorCode>' 뿐이다."""

    def __init__(self, operation: str, error: Exception | None = None, code: str = ""):
        self.text = f"{operation}: {code if _CODE_RE.match(code) else error_code(error)}"
        super().__init__(self.text)


def error_code(error: Exception) -> str:
    """botocore ClientError 의 오류 코드, 없으면 예외 종류. 문장은 쓰지 않는다."""
    code = ""
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code") or "")
    if not _CODE_RE.match(code):
        code = type(error).__name__
    return code if _CODE_RE.match(code) else "Error"


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ms(moment) -> int:
    return int(moment.timestamp() * 1000)


def _cut(text, limit: int = TEXT_LIMIT):
    if text is None:
        return None
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def _arn_tail(match) -> str:
    tail = re.split(r"[:/]", match.group(0).rstrip(":/"))[-1]
    return tail or "<arn>"


def _data_host(match) -> str:
    labels = match.group(1).rstrip(".").split(".")
    first = labels[1] if labels[0].lower() in _CACHE_ROLE_LABELS and len(labels) > 1 else labels[0]
    return f"{first}.{match.group(2).lower()}"


def scrub_text(text: str, account_id: str = "") -> str:
    """문자열 하나에서 계정·호스트 식별자를 지운다. 트레이스 id 는 그대로 둔다."""
    if TRACE_RE.match(text):
        return text
    text = _ARN_RE.sub(_arn_tail, text)
    if account_id:      # 빈 문자열을 str.replace 에 넘기면 글자마다 끼어든다
        text = text.replace(account_id, "<account>")
    text = _ACCOUNT_RE.sub("<account>", text)
    text = _DATA_HOST_RE.sub(_data_host, text)
    text = _AWS_HOST_RE.sub(lambda m: m.group(1).split(".")[0] + ".aws", text)
    text = _NODE_NAME_RE.sub("<node>", text)
    return _PRIVATE_IP_RE.sub("<ip>", text)


def scrub(value, account_id: str = ""):
    """응답 전체(중첩 dict·list)의 문자열 값에 scrub_text 를 적용한다. 키와 숫자는 건드리지 않는다."""
    if isinstance(value, str):
        return scrub_text(value, account_id)
    if isinstance(value, dict):
        return {k: scrub(v, account_id) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, account_id) for v in value]
    return value


def rule_text(check: dict) -> str:
    """ABNORMAL 기준을 사람이 읽는 문장으로. DB 대상의 실시간 상태(agent_api._rule_text)와 같은 표기여야 한다:
    같은 종류의 표가 화면마다 다르게 읽히지 않게, 그리고 화면의 표기 변환(health-model.js healthRuleText)을 함께 쓰게.
    이 모듈은 같은 폴더의 모듈을 import 하지 않으므로 식을 옮겨 두고, 시험이 모든 점검에서 두 결과가 같은지 대조한다."""
    parts = []
    if check.get("abnormal"):
        op, th = check["abnormal"]
        parts.append(f"{'≥' if op == '>=' else '<'} {th:,}" if isinstance(th, (int, float)) else f"{op} {th}")
    if check.get("ratio"):
        k, floor = check["ratio"]
        parts.append(f"직전 1시간 평균의 {k}배 이상 (현재값 ≥ {floor:,})")
    if check.get("kind") == "collector":
        parts.append("1 미만이면 수집 실패")
    return " 또는 ".join(parts) or "-"


def evaluate_check(check: dict, points: list, now: float, since: float, judge) -> dict:
    """CloudWatch 1분 값으로 점검 하나를 판정한다. workflow healthcheck._run_cloudwatch 와 같은 규칙:
    최신 값이 600초보다 오래되면 UNKNOWN, 기준선 = now-65분 ~ now-5분 평균, since 이후 최악값도 같은 임계로 판정.
    points = [(epoch 초, 값)] 시간순."""
    if not points:
        return {"status": "UNKNOWN", "value": None, "baseline_1h": None, "peak": None,
                "note": "no_data: CloudWatch 데이터포인트 없음"}
    last_ts, value = points[-1]
    age = now - last_ts
    if age > HEALTH_STALE_S:
        return {"status": "UNKNOWN", "value": value, "baseline_1h": None, "peak": None,
                "note": f"stale: 최신 데이터포인트 {int(age)}초 전"}
    base = [v for ts, v in points if now - 65 * 60 <= ts < now - 5 * 60]
    b1h = sum(base) / len(base) if base else None
    status, reason = judge(check, value, b1h)
    recent = [v for ts, v in points if ts >= since]
    lower = (check.get("abnormal") or (">=",))[0] == "<"
    peak = (min if lower else max)(recent) if recent else None
    if status == "OK" and peak is not None and peak != value:
        peak_status, why = judge(check, peak, b1h)
        if peak_status == "ABNORMAL":
            status, reason = peak_status, f"최근 15m 최악 {peak:g} ({why}), 현재 {value:g}"
    return {"status": status, "value": value, "baseline_1h": b1h, "peak": peak,
            "note": reason or f"최신 데이터포인트 {int(age)}초 전"}


def _total(points):
    return sum(v for _, v in points) if points else None


def _peak(points):
    return max(v for _, v in points) if points else None


def _count(value):
    return int(round(value)) if value is not None else None


def _round(value, digits: int = 1):
    return round(value, digits) if value is not None else None


def _series(points):
    return [[ts, round(v, 3)] for ts, v in points]


def _dims(reference: dict) -> dict:
    return {d.get("Name"): d.get("Value") for d in reference.get("Dimensions") or [] if d.get("Name")}


def _references(item: dict) -> dict:
    """MetricReferences 중 ApplicationSignals 네임스페이스의 것만, 지표 이름으로."""
    return {r.get("MetricName"): r for r in item.get("MetricReferences") or [] if r.get("Namespace") == NAMESPACE}


def _host_of(identifier: str) -> str:
    """RemoteResourceIdentifier '[db_name|]address[|port]' 에서 주소만."""
    parts = [p for p in str(identifier).replace("^|", "").split("|") if p]
    if len(parts) > 1 and parts[-1].isdigit():
        parts.pop()
    return parts[-1] if parts else ""


def _service_name(remote: str) -> str:
    """'payment-service:8080', 'payment-service.shop.svc.cluster.local:8080' → 'payment-service'."""
    host = str(remote).split(":")[0]
    return host.split(".")[0] if host.endswith(".svc.cluster.local") or ".svc" in host else host


def classify_remote(key: dict, dims: dict, known: set) -> tuple[str, str]:
    """의존성 한 건 → (remote_type, remote_name). remote_type: service | database | cache | aws | other."""
    key_type = key.get("Type") or ""
    remote = dims.get("RemoteService") or key.get("Name") or key.get("Identifier") or ""
    resource_type = dims.get("RemoteResourceType") or key.get("ResourceType") or ""
    identifier = dims.get("RemoteResourceIdentifier") or (key.get("Identifier") if key_type != "Service" else "") or ""
    engine = str(remote).lower()
    if key_type == "Service":
        return "service", key.get("Name") or _service_name(remote)
    if engine in _CACHE_ENGINES or "cache" in resource_type.lower():
        return "cache", _host_of(identifier) or str(remote)
    if engine in _DB_ENGINES or resource_type.startswith("DB::") or "::RDS::" in resource_type:
        return "database", _host_of(identifier) or str(remote)
    if dims.get("RemoteEnvironment") or _service_name(remote) in known:
        return "service", _service_name(remote)
    if str(remote).startswith("AWS::") or key_type.startswith("AWS::"):
        return "aws", str(remote)
    return "other", str(remote) or "unknown"


def _exception_text(entity_path: list) -> str | None:
    for entity in reversed(entity_path or []):
        for exc in entity.get("Exceptions") or []:
            text = ": ".join(str(x) for x in (exc.get("Name"), exc.get("Message")) if x)
            if text:
                return _cut(text)
    return None


def root_cause(summary: dict) -> dict | None:
    """TraceSummary 의 Fault/Error/ResponseTime RootCauses 첫 항목 → {kind, service, path, exception}."""
    for kind, field in (("fault", "FaultRootCauses"), ("error", "ErrorRootCauses"), ("slow", "ResponseTimeRootCauses")):
        for cause in summary.get(field) or []:
            services = [s for s in cause.get("Services") or [] if s.get("Name")]
            if not services:
                continue
            names = []
            for service in services:
                if not names or names[-1] != service["Name"]:
                    names.append(service["Name"])
            last = services[-1]
            for entity in (last.get("EntityPath") or [])[1:4]:    # 마지막 서비스 안에서 원인까지의 경로
                if entity.get("Name") and entity["Name"] != names[-1]:
                    names.append(entity["Name"])
            exception = None
            for service in reversed(services):
                exception = _exception_text(service.get("EntityPath"))
                if exception:
                    break
            return {"kind": kind, "service": last["Name"], "path": _cut(" > ".join(str(n) for n in names), 200),
                    "exception": exception}
    return None


def _annotations(document: dict, depth: int = 0):
    """구간 문서와 그 하위 구간의 annotation dict 들."""
    if isinstance(document.get("annotations"), dict):
        yield document["annotations"]
    if depth < 6:
        for sub in document.get("subsegments") or []:
            if isinstance(sub, dict):
                yield from _annotations(sub, depth + 1)


def trace_environment_ok(documents: list, prefix: str) -> bool:
    """구간 중 하나라도 이 클러스터의 Application Signals environment annotation 을 갖는가."""
    for document in documents:
        for annotations in _annotations(document):
            for key in _ENV_ANNOTATIONS:
                value = annotations.get(key)
                if isinstance(value, str) and value.startswith(prefix):
                    return True
    return False


def build_spans(documents: list) -> tuple[list, bool]:
    """X-Ray 구간 문서들 → 화면용 span 목록(깊이 우선, 시작 시각 순). 반환: (spans, truncated)."""
    nodes = {}

    def collect(document: dict, service: str, parent, is_segment: bool, depth: int):
        xid = document.get("id")
        if not isinstance(xid, str) or xid in nodes:
            return
        nodes[xid] = {"doc": document, "service": service, "parent": parent, "segment": is_segment, "children": []}
        if depth < 30:
            for sub in document.get("subsegments") or []:
                if isinstance(sub, dict):
                    collect(sub, service, xid, False, depth + 1)

    for document in documents:
        collect(document, str(document.get("name") or "unknown"), document.get("parent_id"), True, 0)

    def started(xid):
        value = nodes[xid]["doc"].get("start_time")
        return value if isinstance(value, (int, float)) else 0

    roots = []
    for xid, node in nodes.items():
        if node["parent"] in nodes and node["parent"] != xid:
            nodes[node["parent"]]["children"].append(xid)
        else:
            roots.append(xid)
    starts = [started(x) for x in nodes if started(x)]
    origin = min(starts) if starts else 0
    spans, truncated, ids = [], False, {}
    stack = [(xid, 0) for xid in sorted(roots, key=started, reverse=True)]
    while stack:
        xid, depth = stack.pop()
        if len(spans) >= MAX_SPANS:
            truncated = True
            break
        node, doc = nodes[xid], nodes[xid]["doc"]
        ids[xid] = f"s{len(spans) + 1}"
        http = doc.get("http") if isinstance(doc.get("http"), dict) else {}
        request = http.get("request") if isinstance(http.get("request"), dict) else {}
        response = http.get("response") if isinstance(http.get("response"), dict) else {}
        sql = doc.get("sql") if isinstance(doc.get("sql"), dict) else None
        annotations = doc.get("annotations") if isinstance(doc.get("annotations"), dict) else {}
        name = str(doc.get("name") or "")
        if node["segment"]:
            operation = annotations.get("aws.local.operation") or annotations.get("aws_local_operation")
            if isinstance(operation, str) and operation and operation not in _SKIP_OPERATIONS:
                name = operation
            elif request.get("method") and request.get("url"):
                name = f"{request['method']} {urlparse(str(request['url'])).path or '/'}"
            kind = "server"
        elif sql is not None:
            kind = "db"
        elif doc.get("namespace") == "remote":
            kind = "client"
        elif doc.get("namespace") == "aws":
            kind = "aws"
        else:
            kind = "local"
        start, end = doc.get("start_time"), doc.get("end_time")
        exception = None
        cause = doc.get("cause") if isinstance(doc.get("cause"), dict) else {}
        for exc in cause.get("exceptions") or []:
            if isinstance(exc, dict):
                text = ": ".join(str(x) for x in (exc.get("type"), exc.get("message")) if x)
                if text:
                    exception = _cut(text)
                    break
        status = response.get("status")
        spans.append({
            "id": ids[xid], "parent": ids.get(node["parent"]), "depth": depth, "service": node["service"],
            "name": _cut(name, 200), "kind": kind,
            "start_offset_ms": int(round((start - origin) * 1000)) if isinstance(start, (int, float)) else None,
            "duration_ms": (int(round((end - start) * 1000))
                            if isinstance(start, (int, float)) and isinstance(end, (int, float)) else None),
            "fault": bool(doc.get("fault")), "error": bool(doc.get("error")),
            "http_status": status if isinstance(status, int) and not isinstance(status, bool) else None,
            # 접속 문자열·사용자·URL 은 넘기지 않는다. 문장만
            "sql": _cut(sql.get("sanitized_query") or sql.get("query")) if sql else None,
            "exception": exception,
        })
        for child in sorted(node["children"], key=started, reverse=True):
            stack.append((child, depth + 1))
    return spans, truncated


_CLUSTER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")


def installed_cluster() -> str:
    """통합 호스트의 설치 마법사가 배포한 EKS 이름. 기록 위치는 실행기가 DBOPS_INSTALLER_DATA 로 알려 준다."""
    base = os.environ.get("DBOPS_INSTALLER_DATA")
    if not base:
        return ""
    try:
        record = json.loads((Path(base) / "deployed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    name = record.get("cluster_name") if isinstance(record, dict) else None
    return name if isinstance(name, str) and _CLUSTER_NAME_RE.fullmatch(name) else ""


class AppSignalsApi:
    def __init__(self, session, region: str, cluster: str, account_id: str, services_path, excluded_paths=None):
        # AWS 호출 없음, 파일 열지 않음. 콘솔 시작은 이 화면 때문에 실패하지 않는다
        self.session, self.region = session, region
        # 화면에 내보내지 않을 제어 요청의 경로 접두사. 주지 않으면 환경변수, 그것도 없으면 /chaos
        self.excluded_paths = parse_excluded_paths(
            os.environ.get(EXCLUDED_PATHS_ENV) if excluded_paths is None else excluded_paths)
        self._cluster = str(cluster or "")
        self.account_id = str(account_id or "")
        # 서비스 목록 파일: 경로, 또는 부를 때마다 경로를 돌려주는 함수 (통합 콘솔의 AI 스택 배포가 목록을 상태
        # 디렉터리에 적으면 그때부터 그 파일을 읽는다. 콘솔을 다시 시작하지 않는다)
        self._services_path = services_path
        self._clients = {}
        self._cache = {}
        self._lock = threading.Lock()
        self._pool = None
        self._account_checked = bool(self.account_id)
        self._app_checks = None
        self._clock = time.time

    # ── 공통 ──
    @property
    def services_path(self) -> Path:
        source = self._services_path
        return Path(source() if callable(source) else source)

    @services_path.setter
    def services_path(self, value) -> None:
        self._services_path = value

    @property
    def cluster(self) -> str:
        """조회할 EKS. 콘솔에 지정된 이름이 없으면 이 호스트의 설치 마법사가 배포한 클러스터를 쓴다.

        마법사 배포는 콘솔이 시작된 뒤에 일어나므로 볼 때마다 설치 기록을 읽는다(작은 로컬 파일 하나)."""
        return self._cluster or installed_cluster()

    @cluster.setter
    def cluster(self, value) -> None:
        self._cluster = str(value or "")

    @property
    def environment_prefix(self) -> str:
        return f"eks:{self.cluster}/" if self.cluster else ""

    def _client(self, name: str):
        with self._lock:
            if name not in self._clients:
                self._clients[name] = self.session.client(name, region_name=self.region, config=Config(
                    connect_timeout=3, read_timeout=10, retries={"max_attempts": 2}))
            return self._clients[name]

    def _call(self, client: str, operation: str, method: str, **kwargs):
        try:
            return getattr(self._client(client), method)(**kwargs)
        except Exception as error:
            raise AwsError(operation, error) from None

    def _executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="appsignals")
            return self._pool

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), timezone.utc)

    def _cached(self, key, ttl: float, build):
        """build() 결과를 ttl 초 동안 다시 쓴다. 실패한 부분이 있는 결과(errors)는 저장하지 않아 '다시 시도'가 바로 조회한다."""
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        value = build()
        # SLO 목록은 (rows, errors) 튜플이다. 예산 보고서 조회가 실패한 결과도 저장하지 않는다
        failed = (isinstance(value, dict) and value.get("errors")) or (
            isinstance(value, tuple) and len(value) == 2 and value[1])
        if not failed:
            with self._lock:
                if len(self._cache) > 200:
                    self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
                self._cache[key] = (now + ttl, value)
        return value

    def _ensure_account(self):
        """계정 ID 가 설정에 없으면(로컬 실행) 처음 한 번 STS 로 읽는다. 실패하면 12자리 패턴 치환만 남는다."""
        if self._account_checked:
            return
        self._account_checked = True
        try:
            account = str(self._client("sts").get_caller_identity().get("Account") or "")
            if re.fullmatch(r"\d{12}", account):
                self.account_id = account
        except Exception:
            pass

    def scrub(self, value):
        return scrub(value, self.account_id)

    def _control(self, value) -> bool:
        """글이나 AWS 응답 조각(dict·list)에 제어 요청의 경로가 있는가."""
        if not self.excluded_paths:
            return False
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=str)
        return mentions_control(value, self.excluded_paths)

    _scrub = scrub

    # ── 서비스 목록 파일 (workflow/app_services.json) ──
    def service_config(self) -> dict:
        """{namespace, target_prefix, services:[이름]}. 파일이 없거나 읽을 수 없으면 서비스가 빈 목록."""
        try:
            data = json.loads(self.services_path.read_text(encoding="utf-8"))
            names = [s["name"] for s in data.get("services") or []
                     if isinstance(s, dict) and isinstance(s.get("name"), str) and SERVICE_RE.match(s["name"])]
            return {"namespace": str(data.get("namespace") or ""), "target_prefix": str(data.get("target_prefix") or "svc-"),
                    "services": names, "missing": False}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {"namespace": "", "target_prefix": "svc-", "services": [], "missing": True}

    def _configured_environment(self, config: dict) -> str:
        return f"{self.environment_prefix}{config['namespace']}" if self.cluster and config["namespace"] else ""

    def _identity(self, service: str, environment: str, config: dict) -> dict:
        investigable = bool(service in config["services"] and environment
                            and environment == self._configured_environment(config))
        return {"service": service, "environment": environment,
                "target_id": config["target_prefix"] + service if investigable else None, "investigable": investigable}

    # ── ListServices ──
    def _reported(self) -> list[dict]:
        """이 클러스터에서 ApplicationSignals 지표를 보고한 서비스 [{service, environment}] (20초 캐시)."""
        def build():
            end = self._now()
            kwargs = {"StartTime": end - timedelta(hours=LIST_HOURS), "EndTime": end, "MaxResults": 100}
            prefix, rows, seen = self.environment_prefix, [], set()
            for _ in range(20):
                response = self._call("application-signals", "ListServices", "list_services", **kwargs)
                for summary in response.get("ServiceSummaries") or []:
                    key = summary.get("KeyAttributes") or {}
                    name, environment = key.get("Name"), key.get("Environment")
                    if key.get("Type") != "Service" or not isinstance(name, str) or not SERVICE_RE.match(name):
                        continue
                    if not isinstance(environment, str) or not environment.startswith(prefix) \
                            or not _ENV_RE.match(environment):
                        continue      # 다른 클러스터·계정 수준 리소스
                    if not _references(summary):
                        continue      # 계측되지 않은 자동 발견 항목 (지표 없음)
                    if (name, environment) not in seen:
                        seen.add((name, environment))
                        rows.append({"service": name, "environment": environment})
                if not response.get("NextToken"):
                    break
                kwargs["NextToken"] = response["NextToken"]
            return rows
        return self._cached(("reported",), CACHE_S, build)

    def resolve(self, service: str) -> dict | None:
        """서비스 이름 → {service, environment, target_id, investigable}. 목록 파일에 있거나 보고된 서비스만."""
        if not self.cluster or not isinstance(service, str) or not SERVICE_RE.match(service):
            return None
        config = self.service_config()
        environment = self._configured_environment(config)
        if service in config["services"] and environment:
            return self._identity(service, environment, config)
        for row in self._reported():
            if row["service"] == service:
                return self._identity(service, row["environment"], config)
        return None

    # ── CloudWatch ──
    def _metric_data(self, queries: dict, start: datetime, end: datetime) -> dict:
        """queries: {key: (dims dict, metric, stat, period)} → {key: [[epoch ms, 값]] 시간순}. 한 번에 500개씩."""
        keys = list(queries)
        out = {key: {} for key in keys}
        for offset in range(0, len(keys), 500):
            chunk = keys[offset:offset + 500]
            kwargs = {
                "MetricDataQueries": [{"Id": f"q{offset + i}", "ReturnData": True, "MetricStat": {
                    "Metric": {"Namespace": NAMESPACE, "MetricName": queries[key][1],
                               "Dimensions": [{"Name": k, "Value": v} for k, v in queries[key][0].items()]},
                    "Period": queries[key][3], "Stat": queries[key][2]}} for i, key in enumerate(chunk)],
                "StartTime": start, "EndTime": end, "ScanBy": "TimestampAscending"}
            for _ in range(20):
                response = self._call("cloudwatch", "GetMetricData", "get_metric_data", **kwargs)
                for result in response.get("MetricDataResults") or []:
                    if result.get("StatusCode") in ("InternalError", "Forbidden"):
                        # 실패한 조회의 빈 결과를 "수집 없음"이나 0 으로 읽지 않게 부분 전체를 실패로 돌린다
                        raise AwsError("GetMetricData", code=str(result["StatusCode"]))
                    key = keys[int(str(result.get("Id"))[1:])]
                    for ts, value in zip(result.get("Timestamps") or [], result.get("Values") or []):
                        if math.isfinite(float(value)):
                            out[key][_ms(ts)] = float(value)
                if not response.get("NextToken"):
                    break
                kwargs["NextToken"] = response["NextToken"]
        return {key: sorted(points.items()) for key, points in out.items()}

    @staticmethod
    def _window(end: datetime, minutes: int) -> dict:
        period = 60 if minutes <= 60 else 180
        return {"start": end - timedelta(minutes=minutes), "end": end, "minutes": minutes, "period_s": period}

    @staticmethod
    def _window_view(window: dict, with_period: bool = True) -> dict:
        out = {"start": _iso(window["start"]), "end": _iso(window["end"]), "minutes": window["minutes"]}
        if with_period:
            out["period_s"] = window["period_s"]
        return out

    # ── SLO ──
    def _slo_rows(self) -> tuple[list, list]:
        """이 클러스터 서비스의 SLO 목록 + 예산 보고서. 반환: (rows, errors). 목록 조회 실패는 AwsError."""
        prefix = self.environment_prefix
        summaries, kwargs = [], {"MaxResults": 50}
        for _ in range(10):
            response = self._call("application-signals", "ListServiceLevelObjectives",
                                  "list_service_level_objectives", **kwargs)
            for summary in response.get("SloSummaries") or []:
                key = summary.get("KeyAttributes") or {}
                environment = key.get("Environment")
                if key.get("Type") == "Service" and isinstance(environment, str) and environment.startswith(prefix) \
                        and summary.get("Arn") and summary.get("Name"):
                    summaries.append(summary)
            if not response.get("NextToken"):
                break
            kwargs["NextToken"] = response["NextToken"]
        reports, errors = {}, []
        now = self._now()
        for offset in range(0, len(summaries), 50):
            try:
                response = self._call("application-signals", "BatchGetServiceLevelObjectiveBudgetReport",
                                      "batch_get_service_level_objective_budget_report", Timestamp=now,
                                      SloIds=[s["Arn"] for s in summaries[offset:offset + 50]])
            except AwsError as error:
                errors.append({"scope": "slo_budget", "error": error.text})
                break
            for report in response.get("Reports") or []:
                reports[report.get("Arn")] = report
        rows = []
        for summary in summaries:
            report = reports.get(summary["Arn"]) or {}
            sli, request_sli = report.get("Sli") or {}, report.get("RequestBasedSli") or {}
            metric = sli.get("SliMetric") or request_sli.get("RequestBasedSliMetric") or {}
            kind = {"LATENCY": "latency", "AVAILABILITY": "availability"}.get(metric.get("MetricType"))
            threshold = sli.get("MetricThreshold", request_sli.get("MetricThreshold"))
            goal = report.get("Goal") or {}
            interval = goal.get("Interval") or {}
            rolling, calendar = interval.get("RollingInterval"), interval.get("CalendarInterval")
            unit = {"MINUTE": "m", "HOUR": "h", "DAY": "d", "MONTH": "mo"}
            if rolling:
                interval_text = f"rolling {rolling.get('Duration')}{unit.get(rolling.get('DurationUnit'), '')}"
            elif calendar:
                interval_text = f"calendar {calendar.get('Duration')}{unit.get(calendar.get('DurationUnit'), '')}"
            else:
                interval_text = None
            total = report.get("TotalBudgetSeconds") or report.get("TotalBudgetRequests")
            remaining = report.get("BudgetSecondsRemaining") if report.get("TotalBudgetSeconds") \
                else report.get("BudgetRequestsRemaining")
            key = summary.get("KeyAttributes") or {}
            rows.append({
                "name": summary["Name"], "service": key.get("Name"), "environment": key.get("Environment"),
                "operation": summary.get("OperationName") or metric.get("OperationName"),
                "kind": kind, "threshold": threshold,
                "unit": {"latency": "ms", "availability": "%"}.get(kind) if threshold is not None else None,
                "goal_pct": goal.get("AttainmentGoal"), "interval": interval_text,
                "attainment_pct": _round(report.get("Attainment"), 3),
                # 예산 보고서를 받지 못한 SLO 의 상태는 모른다 (None). INSUFFICIENT_DATA 로 바꿔 쓰지 않는다
                "status": report.get("BudgetStatus") if report.get("BudgetStatus") in
                ("OK", "WARNING", "BREACHED", "INSUFFICIENT_DATA") else None,
                "budget_remaining_pct": _round(100.0 * remaining / total, 1) if total and remaining is not None else None,
            })
        rows.sort(key=lambda r: (str(r["service"]), str(r["operation"]), r["name"]))
        return rows, errors

    def _slos_cached(self) -> tuple[list, list]:
        return self._cached(("slo",), CACHE_S, self._slo_rows)

    @staticmethod
    def _slo_summary(rows: list) -> dict:
        return {"total": len(rows), "breaching": sum(1 for r in rows if r["status"] == "BREACHED")}

    def slos(self) -> dict:
        """route 4."""
        if not self.cluster:
            return {"state": "no_cluster", "slos": [], "errors": []}
        self._ensure_account()
        rows, errors = self._slos_cached()
        public = [{k: r[k] for k in ("name", "service", "operation", "kind", "threshold", "unit", "goal_pct", "interval",
                                     "attainment_pct", "status", "budget_remaining_pct")} for r in rows]
        return self.scrub({"state": "ok" if public else "none", "slos": public, "errors": errors})

    # ── route 1 ──
    def expected(self, reported: list | None = None) -> list[dict]:
        config = self.service_config()
        environment = self._configured_environment(config)
        found = {(r["service"], r["environment"]) for r in reported or []}
        return [{"service": name, "reported": bool(environment and (name, environment) in found)}
                for name in config["services"]]

    def overview(self, minutes: int, investigate_ready: bool) -> dict:
        if not self.cluster:
            return {"state": "no_cluster", "services": [], "expected": self.expected(), "investigate_ready": False,
                    "errors": [], "notes": []}
        self._ensure_account()
        return self.scrub({**self._cached(("overview", minutes), CACHE_S, lambda: self._overview(minutes)),
                           "investigate_ready": bool(investigate_ready)})

    def _overview(self, minutes: int) -> dict:
        reported = self._reported()
        config = self.service_config()
        order = {name: i for i, name in enumerate(config["services"])}
        rows = sorted(reported, key=lambda r: (order.get(r["service"], len(order)), r["service"], r["environment"]))
        rows = rows[:MAX_SERVICES]
        window = self._window(self._now(), minutes)
        base = {"cluster": self.cluster, "environment_prefix": self.environment_prefix,
                "window": self._window_view(window), "expected": self.expected(reported)}
        if not rows:
            return {"state": "no_services", **base, "services": [], "errors": [], "notes": []}
        errors = []
        queries = {}
        for i, row in enumerate(rows):
            dims = {"Environment": row["environment"], "Service": row["service"]}
            queries[(i, "requests")] = (dims, "Latency", "SampleCount", window["period_s"])
            queries[(i, "p99")] = (dims, "Latency", "p99", window["period_s"])
            queries[(i, "fault")] = (dims, "Fault", "Sum", window["period_s"])
            queries[(i, "error")] = (dims, "Error", "Sum", window["period_s"])
        metrics_future = self._executor().submit(self._metric_data, queries, window["start"], window["end"])
        slo_rows = None
        try:
            slo_rows, slo_errors = self._slos_cached()
            errors.extend(slo_errors)
        except AwsError as error:
            errors.append({"scope": "slo", "error": error.text})
        try:
            data = metrics_future.result()
        except AwsError as error:
            data = None
            errors.append({"scope": "metrics", "error": error.text})
        services = []
        for i, row in enumerate(rows):
            item = self._identity(row["service"], row["environment"], config)
            if data is None:    # 지표 조회 실패: 값을 0 으로 채우지 않는다
                item.update(golden=None, collected=None, series=None)
            else:
                requests, p99, fault, error = (data[(i, k)] for k in ("requests", "p99", "fault", "error"))
                total, faults = _total(requests), _total(fault)
                item["golden"] = {
                    "requests": _count(total), "latency_p99_ms": _round(_peak(p99)),
                    "fault": _count(faults), "error": _count(_total(error)),
                    "fault_rate_pct": _round(100.0 * faults / total, 2) if total and faults is not None else None}
                item["collected"] = {"latency": bool(requests or p99), "fault": bool(fault), "error": bool(error)}
                item["series"] = {"latency_p99_ms": _series(p99), "requests": _series(requests), "fault": _series(fault)}
            if slo_rows is None:
                item["slo"] = None
            else:
                item["slo"] = self._slo_summary([r for r in slo_rows if r["service"] == row["service"]
                                                 and r["environment"] == row["environment"]])
            services.append(item)
        in_scope = {(r["service"], r["environment"]) for r in rows}
        return {"state": "ok", **base, "services": services,
                "slo_summary": self._slo_summary([r for r in slo_rows if (r["service"], r["environment"]) in in_scope])
                if slo_rows is not None else None,
                "errors": errors, "notes": [NOTE_SAMPLED, NOTE_P99, NOTE_FAULT_RATE]}

    # ── route 2 ──
    def service(self, service: str, minutes: int) -> dict | None:
        identity = self.resolve(service)
        if identity is None:
            return None
        self._ensure_account()
        return self.scrub(self._cached(("service", identity["service"], identity["environment"], minutes), CACHE_S,
                                       lambda: self._service(identity, minutes)))

    def _list(self, operation: str, method: str, field: str, key: dict, start: datetime, end: datetime, limit: int):
        items, kwargs = [], {"StartTime": start, "EndTime": end, "KeyAttributes": key, "MaxResults": 100}
        for _ in range(10):
            response = self._call("application-signals", operation, method, **kwargs)
            items.extend(response.get(field) or [])
            if not response.get("NextToken") or len(items) >= limit:
                break
            kwargs["NextToken"] = response["NextToken"]
        return items[:limit]

    def _service(self, identity: dict, minutes: int) -> dict:
        window = self._window(self._now(), minutes)
        key = {"Type": "Service", "Name": identity["service"], "Environment": identity["environment"]}
        # 목록 API 는 시작·끝을 정시로 맞춘다. 짧은 구간이 한 시각으로 접히지 않게 정시로 넓혀 목록만 받는다 (지표는 정확한 구간)
        list_start = window["start"].replace(minute=0, second=0, microsecond=0)
        list_end = window["end"].replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        pool, errors = self._executor(), []
        futures = {
            "operations": pool.submit(self._list, "ListServiceOperations", "list_service_operations",
                                      "ServiceOperations", key, list_start, list_end,
                                      MAX_OPERATIONS + CONTROL_LIST_MARGIN),
            "dependencies": pool.submit(self._list, "ListServiceDependencies", "list_service_dependencies",
                                        "ServiceDependencies", key, list_start, list_end,
                                        MAX_DEPENDENCIES + CONTROL_LIST_MARGIN),
            "dependents": pool.submit(self._list, "ListServiceDependents", "list_service_dependents",
                                      "ServiceDependents", key, list_start, list_end,
                                      MAX_DEPENDENCIES + CONTROL_LIST_MARGIN),
        }
        listed = {}
        for scope, future in futures.items():
            try:
                listed[scope] = future.result()
            except AwsError as error:
                listed[scope] = None
                errors.append({"scope": scope, "error": error.text})
        # 제어 요청(장애 주입 스위치 등)의 오퍼레이션과 그 오퍼레이션에 딸린 의존성·호출자 행은 지표를 조회하기 전에 뺀다.
        # 행 전체를 본다: 오퍼레이션 이름 칸이 비어 있어도 지표 차원(Operation, RemoteOperation)에 제어 경로가 있으면
        # 화면의 remote_operation 과 지표 조회에 그 이름이 쓰인다
        limits = {"operations": MAX_OPERATIONS, "dependencies": MAX_DEPENDENCIES, "dependents": MAX_DEPENDENCIES}
        for scope, items in listed.items():
            if items is not None:
                listed[scope] = [item for item in items if not self._control(item)][:limits[scope]]
        slo_rows = None
        try:
            slo_rows, slo_errors = self._slos_cached()
            errors.extend(slo_errors)
        except AwsError as error:
            errors.append({"scope": "slo", "error": error.text})
        try:
            known = {r["service"] for r in self._reported()}
        except AwsError:
            known = set()
        known.update(self.service_config()["services"])

        period, queries = window["period_s"], {}
        operations = []
        for i, item in enumerate(listed["operations"] or []):
            refs = _references(item)
            operations.append({"operation": str(item.get("Name") or "")})
            if "Latency" in refs:
                queries[("op", i, "requests")] = (_dims(refs["Latency"]), "Latency", "SampleCount", period)
                queries[("op", i, "p99")] = (_dims(refs["Latency"]), "Latency", "p99", period)
            for metric in ("Fault", "Error"):
                if metric in refs:
                    queries[("op", i, metric.lower())] = (_dims(refs[metric]), metric, "Sum", period)

        def edges(scope: str, items: list, key_field: str, operation_field: str) -> list:
            rows = []
            for i, item in enumerate(items or []):
                refs = _references(item)
                dims = _dims(refs["Latency"]) if "Latency" in refs else {}
                attributes = item.get(key_field) or {}
                if scope == "dependents":
                    environment = attributes.get("Environment")
                    if attributes.get("Type") == "Service" and not (
                            isinstance(environment, str) and environment.startswith(self.environment_prefix)):
                        continue      # 다른 클러스터의 호출자는 이 화면의 범위 밖이다
                    kind = "service" if attributes.get("Type") == "Service" else (
                        "aws" if str(attributes.get("Type") or "").startswith("AWS::") else "other")
                    name = attributes.get("Name") or attributes.get("Identifier") or "unknown"
                else:
                    kind, name = classify_remote(attributes, dims, known)
                rows.append({"index": i, "operation": str(item.get("OperationName") or ""), "remote_type": kind,
                             # 이름을 여기서 미리 지운다: 지운 뒤 같아지는 이름(writer·reader 엔드포인트, 서로 다른 pod IP)이
                             # 의존성 지도에서 같은 id 의 노드 두 개가 되지 않고 하나로 합쳐지게
                             "remote_name": scrub_text(str(name), self.account_id),
                             "remote_operation": str(item.get(operation_field) or dims.get("RemoteOperation") or "")})
                if "Latency" in refs:
                    queries[(scope, i, "calls")] = (dims, "Latency", "SampleCount", period)
                    queries[(scope, i, "p99")] = (dims, "Latency", "p99", period)
                if "Fault" in refs:
                    queries[(scope, i, "fault")] = (_dims(refs["Fault"]), "Fault", "Sum", period)
            return rows

        dependencies = edges("dependencies", listed["dependencies"], "DependencyKeyAttributes", "DependencyOperationName")
        dependents = edges("dependents", listed["dependents"], "DependentKeyAttributes", "DependentOperationName")
        data = None
        if queries:
            try:
                data = self._metric_data(queries, window["start"], window["end"])
            except AwsError as error:
                errors.append({"scope": "metrics", "error": error.text})

        def points(*key):
            return data.get(key, []) if data is not None else []

        for i, row in enumerate(operations):
            requests, p99, fault, error = (points("op", i, k) for k in ("requests", "p99", "fault", "error"))
            row.update(requests=_count(_total(requests)), latency_p99_ms=_round(_peak(p99)),
                       fault=_count(_total(fault)), error=_count(_total(error)),
                       series={"latency_p99_ms": _series(p99), "fault": _series(fault)} if data is not None else None)
        # 프로브(/health 류)는 맨 뒤, 나머지는 요청 수가 많은 순 (제어 요청의 오퍼레이션은 위에서 이미 뺐다)
        operations.sort(key=lambda r: (bool(_PROBE_RE.search(r["operation"])), -(r["requests"] or 0), r["operation"]))

        def finish(scope: str, rows: list) -> list:
            for row in rows:
                i = row.pop("index")
                row.update(calls=_count(_total(points(scope, i, "calls"))),
                           latency_p99_ms=_round(_peak(points(scope, i, "p99"))),
                           fault=_count(_total(points(scope, i, "fault"))))
            rows.sort(key=lambda r: (-(r["calls"] or 0), r["operation"], r["remote_name"]))
            return rows

        dependencies, dependents = finish("dependencies", dependencies), finish("dependents", dependents)
        me = identity["service"]
        nodes, links = {me: "service"}, {}

        def link(source: str, target: str, row: dict):
            edge = links.setdefault((source, target), {"from": source, "to": target, "calls": None, "fault": None})
            for field in ("calls", "fault"):
                if row[field] is not None:
                    edge[field] = (edge[field] or 0) + row[field]

        for row in dependencies:
            if row["remote_name"] != me:
                nodes.setdefault(row["remote_name"], row["remote_type"])
                link(me, row["remote_name"], row)
        for row in dependents:
            if row["remote_name"] != me:
                nodes.setdefault(row["remote_name"], row["remote_type"])
                link(row["remote_name"], me, row)
        slos = None
        if slo_rows is not None:
            slos = [{k: r[k] for k in ("name", "operation", "kind", "goal_pct", "attainment_pct", "status",
                                       "budget_remaining_pct")}
                    for r in slo_rows if r["service"] == me and r["environment"] == identity["environment"]]
        return {"service": identity, "window": self._window_view(window),
                "operations": operations if listed["operations"] is not None else None,
                "dependencies": dependencies if listed["dependencies"] is not None else None,
                "dependents": dependents if listed["dependents"] is not None else None,
                "map": {"nodes": [{"id": name, "kind": kind} for name, kind in nodes.items()],
                        "edges": list(links.values())},
                "slos": slos, "errors": errors}

    # ── route 3 ──
    def _checks(self, load_checks) -> list:
        if self._app_checks is None:
            self._app_checks = list((load_checks() or {}).get("application") or [])
        return self._app_checks

    def health(self, service: str, load_checks, judge) -> dict | None:
        """워크플로의 애플리케이션 Health Check 를 지금 시점으로 판정한다 (조사의 헬스 체크와 같은 식·임계).
        최악값은 최근 15분에서 본다."""
        identity = self.resolve(service)
        if identity is None:
            return None
        self._ensure_account()
        key = ("health", identity["service"], identity["environment"])
        return self.scrub(self._cached(key, HEALTH_CACHE_S, lambda: self._health(identity, load_checks, judge)))

    def _health(self, identity: dict, load_checks, judge) -> dict:
        now = self._clock()
        since = now - 15 * 60
        checks = self._checks(load_checks)
        context = {"SVC": identity["service"], "ENV": identity["environment"]}
        queries = {}
        for i, check in enumerate(checks):
            if check.get("kind") == "cloudwatch" and check.get("namespace") == NAMESPACE and check.get("metric"):
                try:
                    dims = {k: str(v).format(**context) for k, v in (check.get("dims") or {}).items()}
                except (KeyError, IndexError):
                    continue      # 이 화면이 모르는 치환자를 쓰는 점검
                queries[i] = (dims, check["metric"], check.get("stat", "Average"), 60)
        failure, data = None, {}
        if queries:
            try:
                data = self._metric_data(queries, datetime.fromtimestamp(now - 65 * 60, timezone.utc),
                                         datetime.fromtimestamp(now, timezone.utc))
            except AwsError as error:
                failure = error.text
        rows = []
        for i, check in enumerate(checks):
            row = {"id": check["id"], "title": check.get("title", check["id"]), "unit": check.get("unit", ""),
                   "kind": check.get("kind"), "rule": rule_text(check),
                   "threshold": (check.get("abnormal") or (None, None))[1]}
            if i not in queries:
                row.update(status="UNKNOWN", value=None, baseline_1h=None, peak=None, points=[],
                           note="check_error: 이 화면이 지원하지 않는 점검 종류")
            elif failure:
                row.update(status="UNKNOWN", value=None, baseline_1h=None, peak=None, points=[],
                           note=f"query_error: {failure}")
            else:
                series = data.get(i, [])
                row.update(evaluate_check(check, [(ts / 1000, v) for ts, v in series], now, since, judge))
                row["points"] = [[ts, v] for ts, v in series if ts / 1000 >= now - HEALTH_POINT_MINUTES * 60]
            rows.append(row)
        return {"service": identity["service"], "target_id": identity["target_id"],
                "observed_at": _iso(datetime.fromtimestamp(now, timezone.utc)),
                "since": _iso(datetime.fromtimestamp(since, timezone.utc)), "checks": rows,
                "counts": {k: sum(1 for r in rows if r["status"] == k) for k in ("ABNORMAL", "OK", "UNKNOWN")},
                "signal": any(r["status"] == "ABNORMAL" and r["id"] in SIGNAL_CHECKS for r in rows)}

    # ── route 5 ──
    @staticmethod
    def filter_expression(service: str, environment: str, kind: str) -> str:
        """X-Ray 필터식. 서비스 이름·environment 는 검증된 값만 들어온다 (따옴표·역슬래시 없음)."""
        if not SERVICE_RE.match(service) or not _ENV_RE.match(environment) or kind not in TRACE_FILTERS:
            raise ValueError("filter")
        condition = {"all": "", "fault": " { fault }", "error": " { error }", "slow": " { responsetime >= 1 }"}[kind]
        return f'service("{service}"){condition} AND annotation[aws.local.environment] = "{environment}"'

    def traces(self, service: str, minutes: int, kind: str) -> dict | None:
        identity = self.resolve(service)
        if identity is None or not _ENV_RE.match(identity["environment"]):
            return None
        self._ensure_account()
        return self.scrub(self._cached(("traces", identity["service"], identity["environment"], minutes, kind), CACHE_S,
                                       lambda: self._traces(identity, minutes, kind)))

    def _traces(self, identity: dict, minutes: int, kind: str) -> dict:
        end = self._now()
        start = end - timedelta(minutes=minutes)
        # 제어 요청은 필터식으로 뺄 수 있는 만큼 빼고(정확한 오퍼레이션 이름), 돌아온 요약을 아래에서 다시 거른다
        expression = " AND ".join([self.filter_expression(identity["service"], identity["environment"], kind),
                                   *control_filter_clauses(self.excluded_paths)])
        found, complete, calls = {}, True, 0
        deadline = time.monotonic() + TRACE_SCAN_SECONDS
        slice_end, scanned_from = end, end
        while complete and slice_end > start:
            slice_start = max(start, slice_end - timedelta(minutes=TRACE_SLICE_MINUTES))
            kwargs = {"StartTime": slice_start, "EndTime": slice_end, "Sampling": False, "FilterExpression": expression}
            while True:
                if calls >= TRACE_CALLS or len(found) >= TRACE_SCAN_LIMIT or time.monotonic() >= deadline:
                    complete = False
                    break
                response = self._call("xray", "GetTraceSummaries", "get_trace_summaries", **kwargs)
                calls += 1
                scanned_from = slice_start
                for summary in response.get("TraceSummaries") or []:
                    if self._control(summary):
                        continue      # 제어 요청의 트레이스: 목록에도 건수에도 넣지 않는다
                    found.setdefault(summary.get("Id"), summary)      # 조각 경계에 걸친 트레이스는 한 번만
                if not response.get("NextToken"):
                    break
                kwargs["NextToken"] = response["NextToken"]
            slice_end = slice_start
        summaries = list(found.values())

        def seconds(summary):
            value = summary.get("Duration")
            if not isinstance(value, (int, float)):
                value = summary.get("ResponseTime")
            return value if isinstance(value, (int, float)) else None

        ranked = sorted((s for s in summaries if isinstance(s.get("Id"), str) and TRACE_RE.match(s["Id"])),
                        key=lambda s: (not s.get("HasFault"), not s.get("HasError"), -(seconds(s) or 0), s["Id"]))
        rows = []
        for summary in ranked[:MAX_TRACES]:
            http = summary.get("Http") or {}
            started = summary.get("StartTime")
            duration = seconds(summary)
            status = http.get("HttpStatus")
            rows.append({
                "trace_id": summary["Id"],
                "start_time": _iso(started) if isinstance(started, datetime) else None,
                "duration_ms": int(round(duration * 1000)) if duration is not None else None,
                "http": {"method": http.get("HttpMethod"), "status": status if isinstance(status, int) else None,
                         "path": _cut(urlparse(str(http["HttpURL"])).path or "/", 200) if http.get("HttpURL") else None},
                "fault": bool(summary.get("HasFault")), "error": bool(summary.get("HasError")),
                "root_cause": root_cause(summary)})
        return {"service": identity["service"],
                "window": {"start": _iso(start), "end": _iso(end), "minutes": minutes},
                "filter": kind, "sampled": True,
                "counts": {"scanned": len(summaries), "fault": sum(1 for s in summaries if s.get("HasFault")),
                           "error": sum(1 for s in summaries if s.get("HasError"))},
                # scan_complete=false 이면 scanned_from 보다 오래된 구간은 훑지 못했다
                "scan_complete": complete, "scanned_from": _iso(scanned_from), "traces": rows}

    # ── route 6 ──
    def trace(self, trace_id: str) -> dict | None:
        """트레이스 한 건. 없는 id, 다른 클러스터의 트레이스, 계측되지 않은 워크로드의 트레이스, 제어 요청의
        트레이스는 모두 None (404)."""
        if not self.cluster or not isinstance(trace_id, str) or not TRACE_RE.match(trace_id):
            return None
        self._ensure_account()
        return self.scrub(self._cached(("trace", trace_id), CACHE_S, lambda: self._trace(trace_id)))

    def _trace(self, trace_id: str) -> dict | None:
        response = self._call("xray", "BatchGetTraces", "batch_get_traces", TraceIds=[trace_id])
        trace = next((t for t in response.get("Traces") or [] if t.get("Id") == trace_id), None)
        if trace is None:
            return None
        documents = []
        for segment in trace.get("Segments") or []:
            try:
                document = json.loads(segment.get("Document") or "")
            except (TypeError, ValueError):
                continue
            if isinstance(document, dict):
                documents.append(document)
        if not trace_environment_ok(documents, self.environment_prefix):
            return None
        if any(self._control(document) for document in documents):
            return None       # 제어 요청(장애 주입 스위치 등)의 트레이스. 목록에 없는 id 를 직접 열어도 보여 주지 않는다
        spans, truncated = build_spans(documents)
        duration = trace.get("Duration")
        return {"trace_id": trace_id,
                "duration_ms": int(round(duration * 1000)) if isinstance(duration, (int, float)) else None,
                # NextToken: 구간이 다음 쪽으로 이어지는 큰 트레이스. 이어 받지 않으므로 잘린 것으로 표시한다
                "truncated": truncated or bool(trace.get("LimitExceeded")) or bool(response.get("NextToken")),
                "spans": spans}
