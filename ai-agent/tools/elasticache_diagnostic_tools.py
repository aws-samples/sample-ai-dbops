"""
ElastiCache (Valkey/Redis) Diagnostic Tools (CloudWatch 전용)

ElastiCache의 CloudWatch 메트릭을 활용한 진단 도구.
DB에 직접 연결하지 않습니다 (Tier 1 전용).
redis_exporter 메트릭은 Prometheus에서 수집합니다.

참고: https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/CacheMetrics.html

COMPLETENESS-2026-10-25 (수집 완전성 보강)
-----------------------------------------
이전 구현은 핵심 18종을 메트릭 1건당 GetMetricStatistics 1회로 조회했다. 그 결과
(1) 호스트 계층(FreeableMemory/SwapUsage/NetworkPackets*)·네트워크 허용량 초과·인증 거부·
데이터 티어링·명령군별 지연처럼 Lua 수집기가 구조적으로 볼 수 없는 영역이 비어 있었고,
(2) 관측 창·수신 데이터포인트 수가 결과에 남지 않아 "0 인지 못 모았는지"를 구분할 수 없었다.

보강 내용
* GetMetricData 일괄 조회(쿼리 상한 분할) — 호출 수를 메트릭 수가 아니라 묶음 수로 묶는다.
* 메트릭 그룹(core/host/network_allowance/memory/replication/auth/latency/commands/
  data_tiering/keyspace) — 기본은 core 만, 비용이 큰 그룹은 호출자가 명시적으로 켠다(옵트인).
* 모든 결과에 observation(창 시작/종료·수집 시각·비원자성) + status(ok/no_data/error/
  access_denied) + datapoints/covered_seconds 를 남긴다. 결측을 0 으로 바꾸지 않는다.
* ListMetrics 기반 발행 메트릭 탐색 도구 — 배포(엔진 버전/데이터 티어링/서버리스)에 따라
  발행 여부가 달라지는 메트릭 이름을 추측하지 않고 확인할 수 있다.
* 목록 조회에 standalone 캐시 클러스터 + 서버리스 캐시를 포함하고, API 단위 실패를 구분한다.

검증은 ai-agent/tests/test_completeness_Valkey_Redis.py(오프라인 하네스)로 고정한다.
"""

import math
import os
import re
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config as BotoConfig
from strands import tool

NAMESPACE = "AWS/ElastiCache"

# 상한 (호출 비용 보호 — 문구가 아니라 실제 분할/절삭으로 강제한다)
_MIN_WINDOW_MINUTES, _MAX_WINDOW_MINUTES = 1, 1440
_MAX_QUERIES_PER_CALL = 100      # GetMetricData 1회에 넣는 쿼리 수 (공식 상한 500 보다 보수적)
_MAX_QUERIES_TOTAL = 400         # 1회 도구 호출이 발행할 쿼리 총량 상한
_MAX_DIMENSION_COMBOS = 200      # ListMetrics 탐색 결과 상한
_MAX_NODES_PER_CALL = 30         # 노드별 조회 대상 상한
_MAX_LIST_ITEMS = 200            # 목록 조회 반환 상한
_PERIOD_SECONDS = 60             # ElastiCache 는 60초 간격으로 발행한다
# fetch 메타의 "NextToken 이 진행하지 않음" 플래그 키 (응답 키 이름 그대로; 자격증명 아님)
_META_PAGINATION_STALLED = "token_not_advancing"
_MAX_PAGES_PER_CHUNK = 8         # GetMetricData 묶음 1건당 NextToken 추적 페이지 상한
_MAX_API_CALLS_PER_FETCH = 40    # 1회 도구 호출의 GetMetricData API 호출 총량 상한
_MAX_PAGES_PER_LIST = 20         # Describe*/ListMetrics 페이지네이션 상한
_MAX_DISCOVERY_PAGES = 10        # 차원/노드 확인용 조회 페이지 상한
_CONNECT_TIMEOUT_SECONDS = 5     # 무기한 대기 금지 (botocore 기본은 60초)
_READ_TIMEOUT_SECONDS = 20
_MAX_ATTEMPTS = 3                # 재시도 포함 총 시도 횟수 (기본 무제한 대기/과다 재시도 방지)
# 목록 상세(VK02-B/VK04-B): 같은 DescribeReplicationGroups 응답만 쓰고, 복제 그룹 수 x 샤드 수로
# 응답이 폭증하지 않도록 중첩마다 상한을 둔다. 공식 LogType 은 slow-log/engine-log 2종이다.
_MAX_LOG_DELIVERY_DETAILS = 4
_MAX_NODE_GROUP_DETAILS = 30
_MAX_MEMBER_DETAILS_PER_RG = 60
_MAX_MEMBER_DETAILS_TOTAL = 600
_MAX_DETAIL_TEXT = 256

# 공식 제약: 캐시 클러스터/복제 그룹 식별자는 영문자로 시작, 영숫자와 하이픈, 1~50자.
# 잘못된 식별자로 CloudWatch 를 조회하면 에러가 아니라 "데이터 없음"이 돌아와 결측으로
# 조용히 오진되므로 호출 전에 막는다.
_ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9\-]{0,49}$")

_DENIED_CODES = ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation",
                 "AuthFailure", "InvalidClientTokenId")


# ---------------------------------------------------------------------------
# 메트릭 카탈로그
#   (결과 키, CloudWatch 메트릭 이름, 단위, 통계)
#   결과 키는 기존 호출부 호환을 위해 core 18종은 메트릭 이름을 그대로 쓴다.
#   추가 통계는 "<메트릭>.<통계>" 키로 구분한다.
# ---------------------------------------------------------------------------
_CORE = [
    ("CPUUtilization", "CPUUtilization", "Percent", "Average"),
    ("CPUUtilization.Maximum", "CPUUtilization", "Percent", "Maximum"),
    ("EngineCPUUtilization", "EngineCPUUtilization", "Percent", "Average"),
    # 엔진 CPU 는 단일 스레드 포화가 평균에 묻힌다 — 최대치를 함께 본다.
    ("EngineCPUUtilization.Maximum", "EngineCPUUtilization", "Percent", "Maximum"),
    ("CurrConnections", "CurrConnections", "Count", "Average"),
    ("CurrConnections.Maximum", "CurrConnections", "Count", "Maximum"),
    ("NewConnections", "NewConnections", "Count", "Sum"),
    ("CacheHits", "CacheHits", "Count", "Sum"),
    ("CacheMisses", "CacheMisses", "Count", "Sum"),
    # CacheHitRate 는 ElastiCache 가 cache_hits/(cache_hits+cache_misses) 로 직접 계산해
    # 발행하는 Percent 지표다(공식 문서). CacheHits/CacheMisses 합으로 파생해도 같은 비율을
    # 얻지만, 결측 구간에서 두 합계가 모두 0 이면 파생값은 0/0 이 되어 "히트율 0%" 과
    # "트래픽 없음" 이 구분되지 않는다. 발행 지표는 그 구간을 결측으로 남기므로 함께 둔다.
    ("CacheHitRate", "CacheHitRate", "Percent", "Average"),
    ("Evictions", "Evictions", "Count", "Sum"),
    ("Reclaimed", "Reclaimed", "Count", "Sum"),
    ("BytesUsedForCache", "BytesUsedForCache", "Bytes", "Average"),
    ("BytesUsedForCache.Maximum", "BytesUsedForCache", "Bytes", "Maximum"),
    ("DatabaseMemoryUsagePercentage", "DatabaseMemoryUsagePercentage", "Percent", "Average"),
    ("DatabaseMemoryUsagePercentage.Maximum", "DatabaseMemoryUsagePercentage", "Percent", "Maximum"),
    ("CurrItems", "CurrItems", "Count", "Average"),
    ("ReplicationLag", "ReplicationLag", "Seconds", "Average"),
    ("ReplicationLag.Maximum", "ReplicationLag", "Seconds", "Maximum"),
    ("NetworkBytesIn", "NetworkBytesIn", "Bytes", "Sum"),
    ("NetworkBytesOut", "NetworkBytesOut", "Bytes", "Sum"),
    ("SetTypeCmds", "SetTypeCmds", "Count", "Sum"),
    ("GetTypeCmds", "GetTypeCmds", "Count", "Sum"),
    ("KeyBasedCmds", "KeyBasedCmds", "Count", "Sum"),
    ("StringBasedCmds", "StringBasedCmds", "Count", "Sum"),
    # 레거시 키 — 엔진/버전에 따라 미발행일 수 있어 no_data 와 미지원을 구분해 보고한다.
    ("CommandLatency", "CommandLatency", "Microseconds", "Average"),
]

_HOST = [
    # 호스트 계층은 Lua(INFO) 로 볼 수 없다 — ElastiCache 는 OS 지표를 노출하지 않는다.
    ("FreeableMemory", "FreeableMemory", "Bytes", "Average"),
    ("FreeableMemory.Minimum", "FreeableMemory", "Bytes", "Minimum"),
    ("SwapUsage", "SwapUsage", "Bytes", "Maximum"),
    ("NetworkPacketsIn", "NetworkPacketsIn", "Count", "Sum"),
    ("NetworkPacketsOut", "NetworkPacketsOut", "Count", "Sum"),
    # [VK-CW-HOST-ADD] 엔진 프로세스의 major page fault 수. 공식 설명이 "높으면 엔진이
    #   스와핑 중이며 성능을 떨어뜨리는 메모리 압박" 이라고 못박는다(CacheMetrics.HostLevel).
    #   SwapUsage 는 '스왑 공간을 얼마나 썼나'(누적 공간)이고 이쪽은 '실제로 디스크에서
    #   페이지를 끌어왔나'(사건 수)라 둘이 다르다 — 스왑이 잡혀 있어도 폴트가 0 이면
    #   지연의 원인이 아니다. deploy.sh 의 CloudWatch exporter 목록에는 이미 있으나
    #   이 도구(직접 CloudWatch 조회)에는 없어 AI 가 질의할 수 없었다. 쿼리 1 개 증가이고
    #   host 그룹은 옵트인이므로 기본 수집량은 변하지 않는다.
    ("MajorPageFaults", "MajorPageFaults", "Count", "Sum"),
]

_NETWORK_ALLOWANCE = [
    # 인스턴스 네트워크 허용량 초과 = "엔진은 한가한데 느리다"의 대표 원인.
    ("NetworkBandwidthInAllowanceExceeded", "NetworkBandwidthInAllowanceExceeded", "Count", "Sum"),
    ("NetworkBandwidthOutAllowanceExceeded", "NetworkBandwidthOutAllowanceExceeded", "Count", "Sum"),
    ("NetworkConntrackAllowanceExceeded", "NetworkConntrackAllowanceExceeded", "Count", "Sum"),
    ("NetworkPacketsPerSecondAllowanceExceeded", "NetworkPacketsPerSecondAllowanceExceeded",
     "Count", "Sum"),
    # [VK-CW-NET-ADD] 위 4 개는 "이미 초과했다"는 사후 카운터다. 아래는 공식 문서가
    #   "burst credit 소진의 선행 지표(leading indicator)" 라고 명시한 baseline 대비
    #   사용률이라, 초과가 나기 전에 같은 그룹에서 예고를 볼 수 있다. 백분율로 정규화돼
    #   있어 인스턴스 타입별 baseline 대역폭을 몰라도 해석된다(100% 초과 = 크레딧 소비 중).
    #   Usage=구간 평균, BaselineMaxUsage=구간 내 초당 최대라 평균이 가리는 마이크로버스트를
    #   잡는다. 네트워크 버스트를 지원하지 않는 큰 타입에서는 미발행이 정상(no_data).
    ("NetworkBaselineUsageInPercentage", "NetworkBaselineUsageInPercentage", "Percent", "Average"),
    ("NetworkBaselineUsageOutPercentage", "NetworkBaselineUsageOutPercentage", "Percent", "Average"),
    ("NetworkBaselineMaxUsageInPercentage", "NetworkBaselineMaxUsageInPercentage",
     "Percent", "Maximum"),
    ("NetworkBaselineMaxUsageOutPercentage", "NetworkBaselineMaxUsageOutPercentage",
     "Percent", "Maximum"),
    # 패킷 허용량(PPS)은 baseline 백분율 계열이 덮지 않는 축이다 — 위 백분율은 대역폭
    #   기준이므로 작은 패킷이 몰리는 워크로드의 PPS 마이크로버스트는 여기서만 보인다.
    #   NetworkPacketsPerSecondAllowanceExceeded 가 0 인데 이 값이 치솟으면 한도에
    #   근접했다는 뜻으로 읽는다. 공식 정의는 "분 안의 초당 최대 버스트".
    ("NetworkMaxPacketsIn", "NetworkMaxPacketsIn", "Count", "Maximum"),
    ("NetworkMaxPacketsOut", "NetworkMaxPacketsOut", "Count", "Maximum"),
    # NetworkMaxBytesIn/Out 은 추가하지 않았다 — 같은 "분 안의 초당 최대" 축을
    #   NetworkBaselineMaxUsage*Percentage 가 baseline 대비 정규화된 형태로 이미 주므로
    #   원시 바이트는 판단을 더하지 않고 쿼리만 늘린다.
]

_MEMORY = [
    ("MemoryFragmentationRatio", "MemoryFragmentationRatio", "None", "Average"),
    ("MemoryFragmentationRatio.Maximum", "MemoryFragmentationRatio", "None", "Maximum"),
    ("DatabaseCapacityUsagePercentage", "DatabaseCapacityUsagePercentage", "Percent", "Maximum"),
    ("DatabaseMemoryUsageCountedForEvictPercentage",
     "DatabaseMemoryUsageCountedForEvictPercentage", "Percent", "Maximum"),
    ("CurrVolatileItems", "CurrVolatileItems", "Count", "Average"),
    ("DB0AverageTTL", "DB0AverageTTL", "Milliseconds", "Average"),
    ("ActiveDefragHits", "ActiveDefragHits", "Count", "Sum"),
]

_REPLICATION = [
    ("ReplicationBytes", "ReplicationBytes", "Bytes", "Average"),
    ("GlobalDatastoreReplicationLag", "GlobalDatastoreReplicationLag", "Seconds", "Maximum"),
    ("MasterLinkHealthStatus", "MasterLinkHealthStatus", "None", "Minimum"),
    ("IsMaster", "IsMaster", "None", "Maximum"),
    ("SaveInProgress", "SaveInProgress", "None", "Maximum"),
    ("TrafficManagementActive", "TrafficManagementActive", "None", "Maximum"),
]

_AUTH = [
    # 인증/인가 거부는 INFO 누적 카운터로는 원인(사유)과 시점을 못 가른다.
    ("AuthenticationFailures", "AuthenticationFailures", "Count", "Sum"),
    ("KeyAuthorizationFailures", "KeyAuthorizationFailures", "Count", "Sum"),
    ("CommandAuthorizationFailures", "CommandAuthorizationFailures", "Count", "Sum"),
]

_LATENCY = [
    ("SuccessfulReadRequestLatency", "SuccessfulReadRequestLatency", "Microseconds", "Average"),
    ("SuccessfulWriteRequestLatency", "SuccessfulWriteRequestLatency", "Microseconds", "Average"),
    ("GetTypeCmdsLatency", "GetTypeCmdsLatency", "Microseconds", "Average"),
    ("SetTypeCmdsLatency", "SetTypeCmdsLatency", "Microseconds", "Average"),
    ("KeyBasedCmdsLatency", "KeyBasedCmdsLatency", "Microseconds", "Average"),
    ("StringBasedCmdsLatency", "StringBasedCmdsLatency", "Microseconds", "Average"),
    ("HashBasedCmdsLatency", "HashBasedCmdsLatency", "Microseconds", "Average"),
    ("SortedSetBasedCmdsLatency", "SortedSetBasedCmdsLatency", "Microseconds", "Average"),
    ("ListBasedCmdsLatency", "ListBasedCmdsLatency", "Microseconds", "Average"),
    ("SetBasedCmdsLatency", "SetBasedCmdsLatency", "Microseconds", "Average"),
    ("EvalBasedCmdsLatency", "EvalBasedCmdsLatency", "Microseconds", "Average"),
    ("PubSubBasedCmdsLatency", "PubSubBasedCmdsLatency", "Microseconds", "Average"),
    ("StreamBasedCmdsLatency", "StreamBasedCmdsLatency", "Microseconds", "Average"),
]

_COMMANDS = [
    ("HashBasedCmds", "HashBasedCmds", "Count", "Sum"),
    ("SortedSetBasedCmds", "SortedSetBasedCmds", "Count", "Sum"),
    ("ListBasedCmds", "ListBasedCmds", "Count", "Sum"),
    ("SetBasedCmds", "SetBasedCmds", "Count", "Sum"),
    ("EvalBasedCmds", "EvalBasedCmds", "Count", "Sum"),
    ("PubSubBasedCmds", "PubSubBasedCmds", "Count", "Sum"),
    ("StreamBasedCmds", "StreamBasedCmds", "Count", "Sum"),
    ("GeoSpatialBasedCmds", "GeoSpatialBasedCmds", "Count", "Sum"),
    ("HyperLogLogBasedCmds", "HyperLogLogBasedCmds", "Count", "Sum"),
]

_DATA_TIERING = [
    # r6gd(데이터 티어링) 전용 — 비티어링 노드에서는 미발행이 정상이므로 no_data 로 구분된다.
    ("BytesReadFromDisk", "BytesReadFromDisk", "Bytes", "Sum"),
    ("BytesWrittenToDisk", "BytesWrittenToDisk", "Bytes", "Sum"),
    ("NumItemsReadFromDisk", "NumItemsReadFromDisk", "Count", "Sum"),
    ("NumItemsWrittenToDisk", "NumItemsWrittenToDisk", "Count", "Sum"),
]

_KEYSPACE = [
    ("KeysTracked", "KeysTracked", "Count", "Average"),
]

METRIC_GROUPS = {
    "core": _CORE,
    "host": _HOST,
    "network_allowance": _NETWORK_ALLOWANCE,
    "memory": _MEMORY,
    "replication": _REPLICATION,
    "auth": _AUTH,
    "latency": _LATENCY,
    "commands": _COMMANDS,
    "data_tiering": _DATA_TIERING,
    "keyspace": _KEYSPACE,
}

# 그룹별 메모: 왜 필요하고, 왜 기본 off 인가 (기본 on 은 core 뿐).
GROUP_NOTES = {
    "core": "기본 수집. CPU/연결/히트율(CacheHits·CacheMisses·CacheHitRate)/메모리/복제/"
            "네트워크 총량 등 상시 판단용.",
    "host": "호스트 계층(FreeableMemory/SwapUsage/패킷 수/MajorPageFaults). "
            "INFO·redis_exporter 에 없음. 비용 소.",
    "network_allowance": "인스턴스 네트워크 허용량 초과 카운터 + baseline 대비 사용률/"
                         "PPS 초당 최대(초과 전 선행 지표). '엔진 한가한데 느림' 판별. 비용 소.",
    "memory": "단편화·evict 대상 비율·휘발성 키/TTL. 메모리 압박 원인 분해. 비용 소.",
    "replication": "복제 바이트/글로벌 데이터스토어 지연/링크 상태/BGSAVE·TrafficManagement 상태.",
    "auth": "인증·키/명령 인가 거부 카운터. 보안·설정 오류 조기 탐지. 비용 소.",
    "latency": "명령군별 지연(13종). 쿼리 수가 커서 조사 기간에만 켠다(옵트인).",
    "commands": "명령군별 호출량(9종). 워크로드 구성 변화 추적용 옵트인.",
    "data_tiering": "데이터 티어링(r6gd) 디스크 I/O. 비티어링 노드에서는 미발행이 정상.",
    "keyspace": "client-side caching(KeysTracked). 엔진/설정에 따라 미발행.",
}

_DEFAULT_GROUPS = "core"

_NODE_GROUPS = {
    "node_core": [
        ("EngineCPUUtilization", "EngineCPUUtilization", "Percent", "Average"),
        ("EngineCPUUtilization.Maximum", "EngineCPUUtilization", "Percent", "Maximum"),
        ("CPUUtilization", "CPUUtilization", "Percent", "Average"),
        ("CurrConnections", "CurrConnections", "Count", "Average"),
        ("BytesUsedForCache", "BytesUsedForCache", "Bytes", "Average"),
        ("Evictions", "Evictions", "Count", "Sum"),
        ("CacheHits", "CacheHits", "Count", "Sum"),
        ("CacheMisses", "CacheMisses", "Count", "Sum"),
        ("ReplicationLag", "ReplicationLag", "Seconds", "Maximum"),
        ("FreeableMemory.Minimum", "FreeableMemory", "Bytes", "Minimum"),
        ("NetworkBytesIn", "NetworkBytesIn", "Bytes", "Sum"),
        ("NetworkBytesOut", "NetworkBytesOut", "Bytes", "Sum"),
        ("IsMaster", "IsMaster", "None", "Maximum"),
    ],
    "node_network_allowance": _NETWORK_ALLOWANCE,
    "node_host": _HOST,
}


# ---------------------------------------------------------------------------
# 공통 헬퍼
# ---------------------------------------------------------------------------
def _boto_config():
    """호출이 무한정 매달리지 않도록 연결/읽기 타임아웃과 재시도 횟수를 고정한다.

    기본 botocore 설정은 read_timeout 60초 + legacy 재시도라서, 한 번의 진단 호출이
    분 단위로 매달릴 수 있다. 진단 도구는 "늦게 정확히"보다 "제한 안에서 상태를 보고"가
    맞으므로 상한을 코드로 강제한다.
    """
    return BotoConfig(
        connect_timeout=_CONNECT_TIMEOUT_SECONDS,
        read_timeout=_READ_TIMEOUT_SECONDS,
        retries={"max_attempts": _MAX_ATTEMPTS, "mode": "standard"},
    )


def _get_cw_client():
    return boto3.client("cloudwatch", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_boto_config())


def _get_ec_client():
    return boto3.client("elasticache", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_boto_config())


def _aws_error_code(exc):
    """botocore ClientError 의 Error.Code (권한 거부와 미존재/스로틀을 구분하기 위함)."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return (response.get("Error") or {}).get("Code")
    return None


def _error_entry(exc):
    code = _aws_error_code(exc)
    status = "access_denied" if code in _DENIED_CODES else "error"
    entry = {"status": status, "error": str(exc)}
    if code:
        entry["error_code"] = code
    if status == "access_denied":
        entry["note"] = "권한 거부 — 데이터 없음(no_data)이 아니다. IAM 정책을 확인해야 한다."
    return entry


def _validate_id(kind, value):
    if not isinstance(value, str) or not _ID_PATTERN.match(value):
        return {
            "status": "invalid_target",
            "invalid_parameter": kind,
            "value": value if isinstance(value, str) else type(value).__name__,
            "expected": "영문자로 시작하는 영숫자/하이픈 1~50자",
            "note": ("식별자가 공식 제약과 달라 조회하지 않았다. CloudWatch 는 잘못된 차원 값에 "
                     "에러가 아니라 '데이터 없음'을 돌려주므로 그대로 조회하면 결측으로 오진된다."),
        }
    return None


def _validate_window(period_minutes):
    if (not isinstance(period_minutes, int) or isinstance(period_minutes, bool)
            or not _MIN_WINDOW_MINUTES <= period_minutes <= _MAX_WINDOW_MINUTES):
        return {"status": "invalid_argument", "invalid_parameter": "period_minutes",
                "expected": "%d..%d 분(정수)" % (_MIN_WINDOW_MINUTES, _MAX_WINDOW_MINUTES),
                "value": period_minutes if isinstance(period_minutes, int)
                         else type(period_minutes).__name__}
    return None


def _window(period_minutes):
    end = datetime.now(timezone.utc)
    return end - timedelta(minutes=period_minutes), end


def _observation(start, end):
    """관측 창의 시작/종료와 비원자성을 결과에 남긴다(값만 보면 어느 구간인지 알 수 없다)."""
    return {
        "window_start_utc": start.isoformat(),
        "window_end_utc": end.isoformat(),
        "window_seconds": int((end - start).total_seconds()),
        "period_seconds": _PERIOD_SECONDS,
        "region": os.getenv("AWS_REGION", "ap-northeast-2"),
        "collected_at_utc": datetime.now(timezone.utc).isoformat(),
        "namespace": NAMESPACE,
        "atomicity": ("컨트롤플레인 조회(Describe*/ListMetrics)와 값 조회(GetMetricData)는 서로 "
                      "다른 시점의 호출이므로 동일 순간의 원자적 snapshot 이 아니다."),
        "collector_revision": "20261025",
    }


def _resolve_groups(spec, available, default):
    """metric_groups 문자열 → 그룹 목록. 알 수 없는 이름은 조회 전에 거부한다."""
    raw = spec if spec is not None else default
    if not isinstance(raw, str):
        return None, {"status": "invalid_argument", "invalid_parameter": "metric_groups",
                      "expected": "콤마 구분 문자열 (사용 가능: %s, all)" % ", ".join(sorted(available)),
                      "value": type(raw).__name__}
    names = [n.strip() for n in raw.split(",") if n.strip()]
    if not names:
        names = [default]
    if "all" in names:
        return sorted(available), None
    unknown = [n for n in names if n not in available]
    if unknown:
        return None, {"status": "invalid_argument", "invalid_parameter": "metric_groups",
                      "unknown_groups": unknown,
                      "available_groups": sorted(available) + ["all"]}
    out = []
    for n in names:
        if n not in out:
            out.append(n)
    return out, None


def _aggregate(stat, values):
    if not values:
        return None
    if stat == "Sum":
        return sum(values)
    if stat == "Maximum":
        return max(values)
    if stat == "Minimum":
        return min(values)
    if stat == "SampleCount":
        return sum(values)
    return sum(values) / len(values)


def _aggregation_label(stat):
    if stat in ("Sum", "SampleCount"):
        return "window_sum"
    if stat == "Maximum":
        return "window_max"
    if stat == "Minimum":
        return "window_min"
    return "datapoint_mean"


def _numeric(value):
    """CloudWatch 값 검증.

    bool(True 는 파이썬에서 1), 문자열, None, NaN, ±Inf 를 수치로 받아들이면 합계/평균이
    조용히 오염된다(예: True 가 1 로 더해져 Sum 이 부풀거나, NaN 한 개가 평균 전체를
    NaN 으로 만든다). 수치로 인정되지 않는 값은 0 으로 바꾸지 않고 '무효'로 세어 공시한다.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value)


def _stamp_key(stamp):
    """타임스탬프를 중복 판정용 키로 정규화한다(키를 못 만들면 None)."""
    if isinstance(stamp, datetime):
        return stamp.astimezone(timezone.utc).isoformat()
    if isinstance(stamp, str) and stamp:
        return stamp
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp):
        return "epoch:%r" % float(stamp)
    return None


def _new_accumulator():
    return {"status": "ok", "by_stamp": {}, "unstamped": [], "invalid": 0, "duplicates": 0,
            "status_codes": set(), "incomplete": False, "timestamps_aligned": True,
            "truncated": False, "messages": []}


def _absorb_result(acc, item):
    """GetMetricDataResult 1건을 누적기에 반영한다.

    - StatusCode 를 전부 해석한다: Complete / PartialData(불완전) / Forbidden(권한) /
      InternalError(오류). 이전 구현은 InternalError 만 보고 PartialData·Forbidden 을
      성공으로 흘려보냈다.
    - Timestamps 를 함께 받아 같은 타임스탬프를 두 번 세지 않는다(페이지 경계/재시도에서
      동일 데이터포인트가 반복 수신될 수 있고, 그대로 extend 하면 Sum 이 과대평가된다).
    """
    code = item.get("StatusCode")
    if code:
        acc["status_codes"].add(code)
    for message in item.get("Messages") or []:
        text = message.get("Value") or ""
        if text and text not in acc["messages"]:
            acc["messages"].append(text)

    if code == "Forbidden":
        acc["status"] = "access_denied"
        acc["error"] = "; ".join(acc["messages"]) or "GetMetricData StatusCode=Forbidden"
        return
    if code == "InternalError":
        acc["status"] = "error"
        acc["error"] = "; ".join(acc["messages"]) or "CloudWatch InternalError"
        return
    if code not in (None, "Complete", "PartialData"):
        acc["status"] = "error"
        acc["error"] = "알 수 없는 StatusCode=%s" % code
        return
    if code == "PartialData":
        # 값은 쓸 수 있으나 창 전체가 아니다 — 창 전체 값으로 읽으면 과소평가된다.
        acc["incomplete"] = True

    values = item.get("Values") or []
    stamps = item.get("Timestamps") or []
    if stamps and len(stamps) != len(values):
        acc["timestamps_aligned"] = False
    for i, raw in enumerate(values):
        number = _numeric(raw)
        if number is None:
            acc["invalid"] += 1
            continue
        key = _stamp_key(stamps[i]) if i < len(stamps) else None
        if key is None:
            acc["unstamped"].append(number)
            continue
        if key in acc["by_stamp"]:
            acc["duplicates"] += 1
            continue
        acc["by_stamp"][key] = number


def _acc_values(acc):
    ordered = [acc["by_stamp"][k] for k in sorted(acc["by_stamp"])]
    return ordered + acc["unstamped"]


def _stamp_bounds(acc):
    """표본 시각 경계(최초/최종)를 by_stamp 키에서 복원한다.

    datetime 유래 키(타임존 있는 ISO8601)만 시각으로 신뢰한다. 문자열/epoch 키가
    섞이면 추정하지 않고 None + coverage="unknown" 으로 공시한다. 현재 시각이나
    창 경계로 대체하지 않는다(미조회 시각을 실측으로 위장하지 않기 위함).
    """
    bounds = []
    for key in acc["by_stamp"]:
        stamp = None
        if isinstance(key, str) and not key.startswith("epoch:"):
            try:
                stamp = datetime.fromisoformat(key)
            except ValueError:
                stamp = None
            if stamp is not None and stamp.tzinfo is None:
                stamp = None
        if stamp is None:
            return None, None, "unknown"
        bounds.append(stamp)
    if not bounds:
        return None, None, "unknown"
    first = min(bounds).astimezone(timezone.utc).isoformat()
    last = max(bounds).astimezone(timezone.utc).isoformat()
    return first, last, ("stamped_only" if acc["unstamped"] else "all")


def _fetch(cw, queries, start, end, unit_by_key=None):
    """queries: [(key, metric_name, dimensions, stat)] -> ({key: 결과}, api_calls, meta)

    GetMetricData 로 일괄 조회한다(메트릭 수만큼 API 를 호출하지 않는다).
    값이 없으면 0 이 아니라 no_data, 권한 거부는 access_denied 로 구분한다.
    페이지 루프와 API 호출 수는 상한으로 끊고, 끊긴 사실을 결과에 남긴다.
    """
    units = unit_by_key or {}
    collected = {}
    index = {}
    payload = []
    for i, (key, metric_name, dims, stat) in enumerate(queries):
        qid = "q%d" % i
        index[qid] = key
        payload.append({
            "Id": qid,
            "MetricStat": {
                "Metric": {"Namespace": NAMESPACE, "MetricName": metric_name,
                           "Dimensions": dims},
                "Period": _PERIOD_SECONDS,
                "Stat": stat,
            },
            "ReturnData": True,
        })

    meta = {"api_calls": 0, "pages": 0, "page_limit_reached": False,
            "api_budget_exhausted": False, _META_PAGINATION_STALLED: False,
            "warnings": [], "chunks": 0}
    api_calls = 0
    for chunk_start in range(0, len(payload), _MAX_QUERIES_PER_CALL):
        chunk = payload[chunk_start:chunk_start + _MAX_QUERIES_PER_CALL]
        chunk_keys = [index[q["Id"]] for q in chunk]
        meta["chunks"] += 1
        token = None
        pages = 0
        seen_tokens = set()
        while True:
            if api_calls >= _MAX_API_CALLS_PER_FETCH:
                # 예산을 넘기면 조용히 멈추지 않고 '끊겼다'를 남긴다.
                meta["api_budget_exhausted"] = True
                for key in chunk_keys:
                    collected.setdefault(key, _new_accumulator())["truncated"] = True
                break
            kwargs = {"MetricDataQueries": chunk, "StartTime": start, "EndTime": end,
                      "ScanBy": "TimestampAscending"}
            if token:
                kwargs["NextToken"] = token
            try:
                resp = cw.get_metric_data(**kwargs)
                api_calls += 1
                pages += 1
                meta["pages"] += 1
            except Exception as exc:   # 조회 실패를 0 으로 간주하지 않는다.
                entry = _error_entry(exc)
                for key in chunk_keys:
                    acc = collected.setdefault(key, _new_accumulator())
                    acc["status"] = entry["status"]
                    acc["error"] = entry.get("error")
                    acc["error_code"] = entry.get("error_code")
                break
            for text in (resp.get("Messages") or []):
                value = text.get("Value") or ""
                if value and value not in meta["warnings"]:
                    meta["warnings"].append(value)
            for item in resp.get("MetricDataResults", []):
                key = index.get(item.get("Id"))
                if key is None:
                    continue
                acc = collected.setdefault(key, _new_accumulator())
                if acc["status"] in ("error", "access_denied"):
                    continue
                _absorb_result(acc, item)
            next_token = resp.get("NextToken")
            if not next_token:
                break
            if next_token in seen_tokens:
                # 동일 토큰 반복은 무한 루프다 — 끊고 사실을 남긴다.
                meta["token_not_advancing"] = True
                for key in chunk_keys:
                    collected.setdefault(key, _new_accumulator())["truncated"] = True
                break
            seen_tokens.add(next_token)
            if pages >= _MAX_PAGES_PER_CHUNK:
                meta["page_limit_reached"] = True
                for key in chunk_keys:
                    collected.setdefault(key, _new_accumulator())["truncated"] = True
                break
            token = next_token

    expected = max(1, int((end - start).total_seconds() // _PERIOD_SECONDS))
    final = {}
    for key, metric_name, _dims, stat in queries:
        acc = collected.get(key)
        if acc is None:
            final[key] = {"value": None, "status": "no_data", "statistic": stat,
                          "metric_name": metric_name,
                          "note": "조회 결과가 돌아오지 않았다(값 0 과 구분)."}
            continue
        if acc["status"] in ("error", "access_denied"):
            entry = {"status": acc["status"], "value": None, "metric_name": metric_name,
                     "statistic": stat, "error": acc.get("error") or acc["status"]}
            if acc.get("error_code"):
                entry["error_code"] = acc["error_code"]
            if acc["status"] == "access_denied":
                entry["note"] = ("권한 거부 — 데이터 없음(no_data)이 아니다. "
                                 "IAM 정책을 확인해야 한다.")
            if acc["status_codes"]:
                entry["status_codes"] = sorted(acc["status_codes"])
            final[key] = entry
            continue

        values = _acc_values(acc)
        if not values:
            entry = {
                "value": None, "statistic": stat, "metric_name": metric_name,
                "status": "invalid_data" if acc["invalid"] else "no_data",
            }
            if acc["invalid"]:
                entry["invalid_values"] = acc["invalid"]
                entry["note"] = ("수신된 값이 모두 수치가 아니다(bool/NaN/Inf/문자열). "
                                 "0 으로 바꾸지 않고 무효로 보고한다.")
            else:
                entry["note"] = ("해당 차원 조합에 데이터포인트가 없다(0 이 아님). 엔진 버전/"
                                 "노드 타입/기능 비활성으로 미발행일 수 있으므로 "
                                 "list_elasticache_published_metrics 로 발행 여부를 확인한다.")
            if acc["truncated"]:
                entry["truncated"] = True
            if acc["status_codes"]:
                entry["status_codes"] = sorted(acc["status_codes"])
            final[key] = entry
            continue

        value = _aggregate(stat, values)
        got = len(values)
        reasons = []
        if got < expected:
            reasons.append("window_not_covered")
        if acc["incomplete"]:
            reasons.append("cloudwatch_partial_data")
        if acc["invalid"]:
            reasons.append("invalid_values_dropped")
        if acc["truncated"]:
            reasons.append("pagination_truncated")
        if not acc["timestamps_aligned"]:
            reasons.append("timestamps_unaligned")
        entry = {
            "value": round(value, 4),
            "status": "ok",
            # GetMetricData 요청에 Unit 을 바인딩하지 않는다(단위 불일치 데이터포인트가 필터되어
            # ok 가 no_data 로 바뀌는 부작용을 피한다). 따라서 이 단위는 공식 카탈로그의 기대
            # 단위이며 응답으로 검증된 값이 아니다 — 기존 unit 키는 그대로 두고 출처만 덧붙인다.
            "unit": units.get(key, ""),
            "unit_source": "catalog_expected_not_requested",
            "unit_verified": False,
            "metric_name": metric_name,
            "statistic": stat,
            "aggregation": _aggregation_label(stat),
            "period_seconds": _PERIOD_SECONDS,
            "datapoints": got,
            "expected_datapoints": expected,
            "covered_seconds": got * _PERIOD_SECONDS,
            # 창을 다 덮지 못한 집계를 창 전체 값으로 읽으면 Sum 이 과소평가된다.
            "partial": bool(reasons),
        }
        if reasons:
            entry["partial_reasons"] = reasons
        if acc["duplicates"]:
            # 같은 타임스탬프 중복 수신분은 버린다(그대로 더하면 Sum 과대평가).
            entry["duplicate_timestamps_dropped"] = acc["duplicates"]
        if acc["invalid"]:
            entry["invalid_values"] = acc["invalid"]
        if acc["by_stamp"]:
            entry["unique_timestamps"] = len(acc["by_stamp"])
        first_sample, last_sample, stamp_coverage = _stamp_bounds(acc)
        # 집계값만 남기면 "언제 측정된 값인가"를 알 수 없다(창 밖 과거 값 오판 위험).
        entry["first_sample_utc"] = first_sample
        entry["last_sample_utc"] = last_sample
        entry["sample_time_coverage"] = stamp_coverage
        if acc["unstamped"]:
            entry["unstamped_values"] = len(acc["unstamped"])
            entry["dedupe"] = "unavailable_for_unstamped_values"
        if acc["status_codes"]:
            entry["status_codes"] = sorted(acc["status_codes"])
        if acc["messages"]:
            entry["messages"] = acc["messages"]
        final[key] = entry

    meta["api_calls"] = api_calls
    return final, api_calls, meta


def _summarize(metrics):
    out = {"requested": len(metrics), "ok": 0, "no_data": 0, "error": 0, "access_denied": 0,
           "invalid_data": 0, "requires_node_dimension": 0, "requires_other_dimension": 0,
           "partial": 0}
    for entry in metrics.values():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if status in out:
            out[status] += 1
        if entry.get("partial"):
            out["partial"] += 1
    return out


def _roll_status(entries, extra_partial=False, extra_error=False):
    """상위 status 는 하위 항목의 오류/권한거부/부분성을 물려받는다.

    이전 구현은 '쿼리 절삭'만 보고 ok 를 돌려줘, 전 항목 권한거부/오류에도 호출자는
    정상으로 읽을 수 있었다. 전부 no_data 인 경우는 발행 안 함/활동 없음과 구분이
    불가능하므로 status 와 별도로 data_status 로 공시한다(값 추정 금지).
    """
    statuses = [e.get("status") for e in entries if isinstance(e, dict)]
    if "access_denied" in statuses:
        return "access_denied"
    if extra_error or "error" in statuses or "invalid_data" in statuses:
        return "error"
    if (extra_partial or "partial" in statuses
            or "unresolved_node_dimension" in statuses
            or "unresolved_target" in statuses
            or "requires_node_dimension" in statuses
            or "requires_other_dimension" in statuses):
        return "partial"
    return "ok"


def _coverage_status(entries):
    """창 커버리지 부분성은 status 와 분리해 공시한다.

    데이터포인트가 창을 다 덮지 않는 것은 오류도 권한 문제도 아니다. status 에 섞으면
    짧은 창/저빈도 지표에서 항상 partial 이 되어 실제 오류·권한거부 신호가 묻힌다.
    """
    flagged = [e for e in entries if isinstance(e, dict) and e.get("partial")]
    if not flagged:
        return {"status": "full", "partial_metrics": []}
    reasons = sorted({r for e in flagged for r in (e.get("partial_reasons") or [])})
    return {"status": "partial", "partial_metrics": sorted(
        e.get("metric_name") or "" for e in flagged), "reasons": reasons}


def _data_status(entries):
    has_ok = any(isinstance(e, dict) and e.get("status") == "ok" for e in entries)
    if has_ok:
        return "has_data"
    if any(isinstance(e, dict) and e.get("status") == "no_data" for e in entries):
        return "no_data"
    return "unknown"


def _source_quality(entry):
    """파생값 계산에 쓸 수 있는지와 부분성 여부."""
    if not isinstance(entry, dict):
        return None, False
    value = _numeric(entry.get("value"))
    if entry.get("status") != "ok" or value is None:
        return None, bool(entry.get("partial"))
    return value, bool(entry.get("partial"))


def _cache_hit_ratio(results):
    """[FullScan3x B4-S07] 결측/조회오류를 0 으로 뭉개면 misses 결측→100%(정상 오판)/
    hits 결측→0%(오판). 결측≠0 을 유지한다.

    추가 교정(2026-10-25): 원천이 부분(partial)이면 파생값도 ok 로 승격하지 않는다.
    창의 1/3 만 덮은 hits 와 전 구간 misses 로 계산한 비율은 창 전체 비율이 아니다.
    """
    _h = results.get("CacheHits", {})
    _m = results.get("CacheMisses", {})
    hits, hits_partial = _source_quality(_h)
    misses, misses_partial = _source_quality(_m)
    if hits is None or misses is None:
        _missing = [k for k, v in (("CacheHits", hits), ("CacheMisses", misses)) if v is None]
        return {"value": None, "status": "unavailable", "missing": _missing,
                "note": "원천이 결측/오류/무효 — 0 으로 대체하지 않는다."}
    partial = hits_partial or misses_partial
    basis = {"CacheHits": {"datapoints": _h.get("datapoints"),
                           "partial": hits_partial},
             "CacheMisses": {"datapoints": _m.get("datapoints"),
                             "partial": misses_partial}}
    if hits + misses <= 0:
        return {"value": None, "status": "no_activity", "partial": partial, "basis": basis}
    out = {"value": round(hits * 100.0 / (hits + misses), 2), "unit": "Percent",
           "status": "partial" if partial else "ok", "partial": partial, "basis": basis}
    if partial:
        out["note"] = ("원천 hits/misses 가 창 전체를 덮지 않아(부분) 이 비율은 창 전체 적중률이 "
                       "아니다. 커버리지가 다른 두 카운터의 비율은 편향될 수 있다.")
    return out


def _allowance_rollup(results):
    """네트워크 허용량 초과 4종 합산.

    교정(2026-10-25): 이 값은 '사건(incident) 수'가 아니다. 서로 다른 4개 카운터의
    기간별 초과 발생량을 더한 것이고, 한 번의 네트워크 포화가 대역폭·PPS·conntrack 를
    동시에 올릴 수 있어 중복 계상된다. 또 원천이 부분이면 합계도 ok 로 승격하지 않는다.
    """
    keys = [k for k, _n, _u, _s in _NETWORK_ALLOWANCE]
    per_metric, present, partial_sources, missing = {}, [], [], []
    for key in keys:
        value, partial = _source_quality(results.get(key))
        if value is None:
            missing.append(key)
            continue
        present.append(value)
        per_metric[key] = value
        if partial:
            partial_sources.append(key)
    if not present:
        return None
    exceeded = sorted(k for k, v in per_metric.items() if v > 0)
    status = "ok" if not missing and not partial_sources else "partial"
    return {"value": round(sum(present), 4), "unit": "Count",
            "status": status,
            "partial": status == "partial",
            "measure": "sum_of_counter_datapoint_sums",
            "not_unique_incident_count": True,
            "observed_metrics": len(present), "missing": missing,
            "partial_sources": partial_sources,
            "per_metric": per_metric,
            "exceeded_metrics": exceeded,
            "lower_bound": bool(missing or partial_sources),
            "interpretation": ("0 보다 크면 인스턴스 네트워크 허용량에 걸린 구간이 있었다는 뜻이다. "
                              "서로 다른 카운터 합계이므로 사건 수/중복 없는 발생 횟수로 읽으면 "
                              "과대평가된다. 어떤 축이 걸렸는지는 exceeded_metrics 로 본다."),
            "note": "0 보다 크면 인스턴스 네트워크 허용량에 걸린 구간이 있었다는 뜻이다."}


# ---------------------------------------------------------------------------
# 목록 상세 (DescribeReplicationGroups 응답 재사용 — 추가 API/로그 읽기 없음)
# ---------------------------------------------------------------------------
_LOG_DESTINATIONS = {
    "cloudwatch-logs": ("CloudWatchLogsDetails", "LogGroup", "cloudwatch_log_group"),
    "kinesis-firehose": ("KinesisFirehoseDetails", "DeliveryStream", "firehose_delivery_stream"),
}


def _detail_text(value, field, flags, keep_prefix=False):
    # 식별자는 잘라 내면 다른 대상을 가리키므로 None 으로 비우고, slots 범위 문자열만 앞부분을 남긴다.
    if value is None or value == "":
        flags.setdefault("unknown_fields", []).append(field)
        return None
    if not isinstance(value, str):
        flags.setdefault("invalid_fields", []).append(field)
        return None
    if len(value) > _MAX_DETAIL_TEXT:
        flags.setdefault("oversize_fields", []).append(field)
        return value[:_MAX_DETAIL_TEXT] if keep_prefix else None
    return value


def _with_flags(entry, flags):
    entry.update(flags)
    return entry


def _log_delivery_details(rg):
    out = {"source": "DescribeReplicationGroups.LogDeliveryConfigurations",
           "log_content_read": False, "limit": _MAX_LOG_DELIVERY_DETAILS}
    if "LogDeliveryConfigurations" not in rg:
        out.update(state="not_reported", total=None, returned=0, truncated=False, entries=[],
                   incomplete_reasons=["log_delivery_not_reported"],
                   note="응답에 필드가 없어 미확인이다. 로그 전달 비활성으로 단정하지 않는다.")
        return out
    raw = rg.get("LogDeliveryConfigurations")
    if not isinstance(raw, list):
        out.update(state="invalid_shape", total=None, returned=0, truncated=False, entries=[],
                   incomplete_reasons=["log_delivery_invalid_shape"],
                   note="목록이 아닌 응답이라 해석하지 않았다(미확인).")
        return out
    all_valid = all(isinstance(cfg, dict) for cfg in raw)
    entries = []
    for cfg in raw[:_MAX_LOG_DELIVERY_DETAILS]:
        if not isinstance(cfg, dict):
            entries.append({"invalid_entry": True})
            continue
        flags = {}
        entry = {
            "log_type": _detail_text(cfg.get("LogType"), "log_type", flags),
            "destination_type": _detail_text(cfg.get("DestinationType"), "destination_type", flags),
            "log_format": _detail_text(cfg.get("LogFormat"), "log_format", flags),
            "status": _detail_text(cfg.get("Status"), "status", flags),
        }
        details = cfg.get("DestinationDetails")
        details = details if isinstance(details, dict) else {}
        known = _LOG_DESTINATIONS.get(entry["destination_type"])
        candidates = [known] if known else list(_LOG_DESTINATIONS.values())
        for block, key, out_key in candidates:
            sub = details.get(block)
            value = sub.get(key) if isinstance(sub, dict) else None
            if known or value is not None:
                entry[out_key] = _detail_text(value, out_key, flags)
        if not known and not any(k in entry for _b, _k, k in _LOG_DESTINATIONS.values()):
            flags.setdefault("unknown_fields", []).append("destination")
        entries.append(_with_flags(entry, flags))
    # 형태가 깨진 항목이 섞이면 정상 구성 개수를 알 수 없으므로 총계를 비운다.
    out.update(state="reported" if raw else "empty_in_response",
               total=len(raw) if all_valid else None, entry_count_in_response=len(raw),
               returned=len(entries), truncated=len(raw) > len(entries), entries=entries,
               incomplete_reasons=[] if all_valid else ["log_delivery_invalid_entry"])
    if not raw:
        out["note"] = ("이 응답에 전달 구성이 0건이라는 뜻이다. 엔진 slowlog 비활성이나 "
                       "로그 부재를 뜻하지 않는다.")
    else:
        out["note"] = "status 는 API 원문이다. active 이외 값을 비활성으로 바꿔 해석하지 않는다."
    return out


def _member_detail(member):
    if not isinstance(member, dict):
        return {"invalid_entry": True}
    flags = {}
    entry = {
        "cache_cluster_id": _detail_text(member.get("CacheClusterId"), "cache_cluster_id", flags),
        "cache_node_id": _detail_text(member.get("CacheNodeId"), "cache_node_id", flags),
        "role": _detail_text(member.get("CurrentRole"), "role", flags),
    }
    return _with_flags(entry, flags)


def _member_list_issue(ng):
    if not isinstance(ng, dict):
        return "node_group_invalid_entry"
    if "NodeGroupMembers" not in ng:
        return "node_group_members_not_reported"
    members = ng.get("NodeGroupMembers")
    if not isinstance(members, list):
        return "node_group_members_invalid_shape"
    if not all(isinstance(m, dict) for m in members):
        return "member_invalid_entry"
    return None


def _topology_details(rg, budget):
    out = {"source": "DescribeReplicationGroups.NodeGroups",
           "limits": {"node_groups": _MAX_NODE_GROUP_DETAILS,
                      "members_per_replication_group": _MAX_MEMBER_DETAILS_PER_RG,
                      "members_per_call": _MAX_MEMBER_DETAILS_TOTAL},
           "role_note": ("role 은 CurrentRole 원문이다. 클러스터 모드 활성 그룹은 API 가 이 값을 "
                         "보고하지 않으므로 None 을 primary/replica 로 추정하지 않는다.")}
    if "NodeGroups" not in rg:
        out.update(state="not_reported", node_group_total=None, node_groups_returned=0,
                   member_total=None, members_returned=0, truncated=False,
                   truncation_reasons=[], node_groups=[],
                   incomplete_reasons=["topology_not_reported"],
                   note="응답에 필드가 없어 미확인이다. 노드 0개로 단정하지 않는다.")
        return out
    raw = rg.get("NodeGroups")
    if not isinstance(raw, list):
        out.update(state="invalid_shape", node_group_total=None, node_groups_returned=0,
                   member_total=None, members_returned=0, truncated=False,
                   truncation_reasons=[], node_groups=[],
                   incomplete_reasons=["topology_invalid_shape"],
                   note="목록이 아닌 응답이라 해석하지 않았다(미확인).")
        return out
    # 총계는 상한과 무관하게 응답 전체를 보고 정한다. 형태가 깨진 항목이 하나라도 있으면
    # 정상 개수를 알 수 없으므로 None 으로 두고 사유만 남긴다(0/추정값으로 메우지 않는다).
    issues = {_member_list_issue(ng) for ng in raw} - {None}
    node_group_total = None if "node_group_invalid_entry" in issues else len(raw)
    member_total = None if issues else sum(len(ng["NodeGroupMembers"]) for ng in raw)
    reasons = set()
    groups = []
    members_returned = 0
    for index, ng in enumerate(raw):
        if index >= _MAX_NODE_GROUP_DETAILS:
            reasons.add("node_group_limit")
            continue
        if not isinstance(ng, dict):
            groups.append({"invalid_entry": True})
            continue
        flags = {}
        group = {
            "node_group_id": _detail_text(ng.get("NodeGroupId"), "node_group_id", flags),
            "slots": _detail_text(ng.get("Slots"), "slots", flags, keep_prefix=True),
        }
        members = ng.get("NodeGroupMembers")
        if not isinstance(members, list):
            group.update(members_state="not_reported" if "NodeGroupMembers" not in ng
                         else "invalid_shape", member_total=None, members=[])
            groups.append(_with_flags(group, flags))
            continue
        detail = []
        for member in members:
            if members_returned >= _MAX_MEMBER_DETAILS_PER_RG:
                reasons.add("members_per_replication_group_limit")
                break
            if budget["remaining"] <= 0:
                reasons.add("members_per_call_limit")
                break
            detail.append(_member_detail(member))
            members_returned += 1
            budget["remaining"] -= 1
        valid_members = all(isinstance(m, dict) for m in members)
        group.update(members_state="reported" if members else "empty_in_response",
                     member_total=len(members) if valid_members else None,
                     members_returned=len(detail),
                     members_truncated=len(detail) < len(members), members=detail)
        groups.append(_with_flags(group, flags))
    out.update(state="reported" if raw else "empty_in_response",
               node_group_total=node_group_total, node_groups_returned=len(groups),
               member_total=member_total, members_returned=members_returned,
               truncated=bool(reasons), truncation_reasons=sorted(reasons),
               node_groups=groups, incomplete_reasons=sorted(issues))
    return out


def _primary_endpoint(rg):
    groups = rg.get("NodeGroups")
    if not isinstance(groups, list) or not groups or not isinstance(groups[0], dict):
        return ""
    endpoint = groups[0].get("PrimaryEndpoint")
    address = endpoint.get("Address") if isinstance(endpoint, dict) else None
    return address if isinstance(address, str) else ""


# ---------------------------------------------------------------------------
# 도구
# ---------------------------------------------------------------------------
@tool
def list_elasticache_clusters(include_standalone: bool = True,
                              include_serverless: bool = True) -> dict:
    """현재 리전의 ElastiCache 클러스터(Valkey/Redis) 목록을 조회합니다.

    복제 그룹 외에 단독(standalone) 캐시 클러스터와 서버리스 캐시까지 포함합니다.
    한 API 가 실패해도 다른 결과를 버리지 않고 errors 에 분리해 보고합니다.
    상한(_MAX_LIST_ITEMS)과 페이지 상한에 걸리면 바깥 페이지 루프까지 멈추고 사실을 남깁니다.
    복제 그룹별 로그 전달 목적지와 NodeGroup/멤버 식별자는 같은 응답에서 상한 안으로만
    돌려주며(log_delivery/topology), 로그 내용은 읽지 않습니다. 상세 절단은 detail_truncated,
    필드 미보고·형태 이상(개수 None)은 detail_incomplete 에 사유별 복제 그룹 수로 따로 남깁니다.
    """
    ec = _get_ec_client()
    clusters, cache_clusters, serverless = [], [], []
    errors = {}
    truncated = {}
    pages = {}
    detail_truncated = {}
    detail_incomplete = {}
    member_budget = {"remaining": _MAX_MEMBER_DETAILS_TOTAL}

    try:
        # paginator 사용 — Replication Group 이 많은 환경에서 누락 방지
        rg_paginator = ec.get_paginator("describe_replication_groups")
        page_count = 0
        for page in rg_paginator.paginate():
            page_count += 1
            hit_cap = False
            for rg in page.get("ReplicationGroups", []):
                if len(clusters) >= _MAX_LIST_ITEMS:
                    truncated["replication_groups"] = True
                    hit_cap = True
                    break
                log_delivery = _log_delivery_details(rg)
                topology = _topology_details(rg, member_budget)
                if log_delivery["truncated"]:
                    detail_truncated["log_delivery_groups"] = \
                        detail_truncated.get("log_delivery_groups", 0) + 1
                if topology["truncated"]:
                    detail_truncated["topology_groups"] = \
                        detail_truncated.get("topology_groups", 0) + 1
                for reason in log_delivery["incomplete_reasons"] + topology["incomplete_reasons"]:
                    detail_incomplete[reason] = detail_incomplete.get(reason, 0) + 1
                clusters.append({
                    "replication_group_id": rg["ReplicationGroupId"],
                    "status": rg["Status"],
                    "description": rg.get("Description", ""),
                    # [FullScan3x B4-S06] engine 자리에 노드타입을 넣던 오류 교정.
                    # Engine(redis/valkey)과 노드타입 분리.
                    "engine": rg.get("Engine", ""),
                    "cache_node_type": rg.get("CacheNodeType", ""),
                    # 형태가 깨지면 len()/get() 예외로 다른 그룹까지 잃던 계산을 helper 총계로 대체.
                    # 확인할 수 없는 개수는 None 이며 사유는 topology/log_delivery 와 detail_incomplete.
                    "num_node_groups": topology["node_group_total"],
                    "num_members": topology["member_total"],
                    "cluster_enabled": bool(rg.get("ClusterEnabled")),
                    "automatic_failover": rg.get("AutomaticFailover", ""),
                    "multi_az": rg.get("MultiAZ", ""),
                    "data_tiering": rg.get("DataTiering", ""),
                    "at_rest_encryption": rg.get("AtRestEncryptionEnabled"),
                    "transit_encryption": rg.get("TransitEncryptionEnabled"),
                    "log_delivery_configurations": log_delivery["total"],
                    "primary_endpoint": _primary_endpoint(rg),
                    "log_delivery": log_delivery,
                    "topology": topology,
                })
            # 상한에 걸렸는데 바깥 페이지 루프를 계속 돌면 결과는 늘지 않고 API 만 쓴다.
            if hit_cap:
                break
            if page_count >= _MAX_PAGES_PER_LIST:
                truncated["replication_groups_pages"] = True
                break
        pages["describe_replication_groups"] = page_count
    except Exception as e:
        errors["describe_replication_groups"] = _error_entry(e)

    if include_standalone:
        try:
            # 복제 그룹에 속하지 않은 단독 노드는 DescribeReplicationGroups 에 나오지 않는다.
            cc_paginator = ec.get_paginator("describe_cache_clusters")
            page_count = 0
            for page in cc_paginator.paginate():
                page_count += 1
                hit_cap = False
                for cc in page.get("CacheClusters", []):
                    if len(cache_clusters) >= _MAX_LIST_ITEMS:
                        truncated["cache_clusters"] = True
                        hit_cap = True
                        break
                    cache_clusters.append({
                        "cache_cluster_id": cc.get("CacheClusterId", ""),
                        "status": cc.get("CacheClusterStatus", ""),
                        "engine": cc.get("Engine", ""),
                        "engine_version": cc.get("EngineVersion", ""),
                        "cache_node_type": cc.get("CacheNodeType", ""),
                        "num_cache_nodes": cc.get("NumCacheNodes"),
                        "availability_zone": cc.get("PreferredAvailabilityZone", ""),
                        "replication_group_id": cc.get("ReplicationGroupId", ""),
                    })
                if hit_cap:
                    break
                if page_count >= _MAX_PAGES_PER_LIST:
                    truncated["cache_clusters_pages"] = True
                    break
            pages["describe_cache_clusters"] = page_count
        except Exception as e:
            errors["describe_cache_clusters"] = _error_entry(e)

    if include_serverless:
        try:
            # 서버리스 캐시는 노드 개념이 없어 CacheClusterId 차원 지표가 발행되지 않는다.
            # botocore 버전이 낮으면 이 API 자체가 없으므로 별도 오류로 남긴다.
            token = None
            page_count = 0
            seen_tokens = set()
            while True:
                kwargs = {"NextToken": token} if token else {}
                resp = ec.describe_serverless_caches(**kwargs)
                page_count += 1
                hit_cap = False
                for sc in resp.get("ServerlessCaches", []):
                    if len(serverless) >= _MAX_LIST_ITEMS:
                        truncated["serverless_caches"] = True
                        hit_cap = True
                        break
                    serverless.append({
                        "serverless_cache_name": sc.get("ServerlessCacheName", ""),
                        "status": sc.get("Status", ""),
                        "engine": sc.get("Engine", ""),
                        "major_engine_version": sc.get("MajorEngineVersion", ""),
                        "metric_dimension": ("CacheClusterId 차원 미발행 — 서버리스 전용 지표를 "
                                             "list_elasticache_published_metrics 로 확인한다"),
                    })
                if hit_cap:
                    break
                next_token = resp.get("NextToken")
                if not next_token:
                    break
                if next_token in seen_tokens:
                    # 같은 토큰이 반복되면 무한 루프다.
                    truncated["serverless_token_not_advancing"] = True
                    break
                seen_tokens.add(next_token)
                if page_count >= _MAX_PAGES_PER_LIST:
                    truncated["serverless_caches_pages"] = True
                    break
                token = next_token
            pages["describe_serverless_caches"] = page_count
        except Exception as e:
            errors["describe_serverless_caches"] = _error_entry(e)

    status = "ok" if not errors and not truncated else "partial"
    if any(entry.get("status") == "access_denied" for entry in errors.values()) and not clusters \
            and not cache_clusters and not serverless:
        status = "access_denied"
    return {
        "clusters": clusters,
        "count": len(clusters),
        "cache_clusters": cache_clusters,
        "cache_cluster_count": len(cache_clusters),
        "serverless_caches": serverless,
        "serverless_count": len(serverless),
        "status": status,
        "errors": errors,
        "truncated": truncated,
        "detail_truncated": detail_truncated,
        "detail_incomplete": detail_incomplete,
        "pages_scanned": pages,
        "observation": {"collected_at_utc": datetime.now(timezone.utc).isoformat(),
                        "region": os.getenv("AWS_REGION", "ap-northeast-2"),
                        "limit_per_kind": _MAX_LIST_ITEMS,
                        "page_limit_per_api": _MAX_PAGES_PER_LIST,
                        "detail_source": "DescribeReplicationGroups 동일 응답(추가 API 없음)"},
    }


@tool
def get_elasticache_metric_catalog() -> dict:
    """조회 가능한 ElastiCache CloudWatch 메트릭 그룹 카탈로그를 반환합니다(AWS 미호출).

    어떤 그룹이 기본 수집이고 어떤 그룹이 옵트인인지, 각 그룹이 무엇을 진단하는지 확인한 뒤
    get_elasticache_cloudwatch_metrics(metric_groups=...) 에 넘길 수 있습니다.
    """
    groups = {}
    for name, entries in METRIC_GROUPS.items():
        groups[name] = {
            "default_on": name == _DEFAULT_GROUPS,
            "queries": len(entries),
            "note": GROUP_NOTES.get(name, ""),
            "keys": [k for k, _n, _u, _s in entries],
        }
    return {
        "namespace": NAMESPACE,
        "default_groups": _DEFAULT_GROUPS,
        "groups": groups,
        "node_groups": {n: {"queries": len(v), "keys": [k for k, _m, _u, _s in v]}
                        for n, v in _NODE_GROUPS.items()},
        "limits": {"queries_per_api_call": _MAX_QUERIES_PER_CALL,
                   "queries_per_tool_call": _MAX_QUERIES_TOTAL,
                   "nodes_per_call": _MAX_NODES_PER_CALL,
                   "period_seconds": _PERIOD_SECONDS,
                   "window_minutes": [_MIN_WINDOW_MINUTES, _MAX_WINDOW_MINUTES]},
        "note": ("발행 여부는 엔진 버전·노드 타입(데이터 티어링)·서버리스 여부에 따라 다르다. "
                 "결측(no_data)과 미지원을 구분해야 하면 "
                 "list_elasticache_published_metrics 를 쓴다."),
    }


@tool
def list_elasticache_published_metrics(cache_cluster_id: str = "",
                                       max_metrics: int = 300) -> dict:
    """ListMetrics 로 실제 발행 중인 ElastiCache 메트릭과 차원 조합을 조회합니다.

    "데이터가 없다"와 "그 메트릭은 이 배포에서 발행되지 않는다"를 구분하기 위한 도구입니다.
    메트릭 이름을 추측하지 않고 확인할 수 있습니다. cache_cluster_id 를 주면 해당 노드로
    한정합니다(빈 문자열이면 리전 전체).

    주의: ListMetrics 에 없다는 것은 '미발행 확정'이 아닙니다(최근 기간에 데이터가 없었거나
    차원 필터/절삭/권한 때문일 수 있음). 그래서 결과 키는 catalog_not_observed 입니다.
    """
    if cache_cluster_id:
        invalid = _validate_id("cache_cluster_id", cache_cluster_id)
        if invalid:
            return invalid
    if not isinstance(max_metrics, int) or isinstance(max_metrics, bool) or max_metrics < 1:
        return {"status": "invalid_argument", "invalid_parameter": "max_metrics",
                "expected": "1 이상의 정수", "value": max_metrics}
    cap = min(max_metrics, _MAX_DIMENSION_COMBOS * 5)

    cw = _get_cw_client()
    dim_filter = [{"Name": "CacheClusterId", "Value": cache_cluster_id}] if cache_cluster_id else []
    found = {}
    total = 0
    pages = 0
    truncated = False
    page_limit_reached = False
    failure = None
    try:
        paginator = cw.get_paginator("list_metrics")
        kwargs = {"Namespace": NAMESPACE}
        if dim_filter:
            kwargs["Dimensions"] = dim_filter
        for page in paginator.paginate(**kwargs):
            pages += 1
            for metric in page.get("Metrics", []):
                total += 1
                if total > cap:
                    truncated = True
                    break
                name = metric.get("MetricName", "")
                dims = sorted(d.get("Name", "") for d in metric.get("Dimensions", []))
                entry = found.setdefault(name, {"dimension_sets": []})
                if dims not in entry["dimension_sets"]:
                    entry["dimension_sets"].append(dims)
            if truncated:
                break
            if pages >= _MAX_PAGES_PER_LIST:
                page_limit_reached = True
                truncated = True
                break
    except Exception as e:
        # 실패해도 그 전까지 확인한 발행 목록은 버리지 않는다(부분 발견 보존).
        failure = _error_entry(e)

    known = set()
    for entries in list(METRIC_GROUPS.values()) + list(_NODE_GROUPS.values()):
        for _k, metric_name, _u, _s in entries:
            known.add(metric_name)

    out = {
        "cache_cluster_id": cache_cluster_id or None,
        "namespace": NAMESPACE,
        "published_metrics": dict(sorted(found.items())),
        "published_count": len(found),
        "discovered": len(found),
        "pages_scanned": pages,
        "truncated": truncated,
        "page_limit_reached": page_limit_reached,
        "limit": cap,
        "observation": {"collected_at_utc": datetime.now(timezone.utc).isoformat(),
                        "region": os.getenv("AWS_REGION", "ap-northeast-2")},
    }
    if failure is not None:
        out["status"] = failure["status"]
        out["error"] = failure.get("error")
        if failure.get("error_code"):
            out["error_code"] = failure["error_code"]
        if failure.get("note"):
            out["note"] = failure["note"]
        out["partial_discovery"] = bool(found)
        out["note_discovery"] = ("ListMetrics 실패를 '미발행(해당 없음)'으로 해석하면 "
                                 "결측을 미지원으로 오진한다. 실패 전에 확인된 목록만 보존했고 "
                                 "미관측 목록(catalog_not_observed)은 계산하지 않았다.")
        return out

    out["status"] = "ok" if not truncated else "partial"
    # 이름을 '미발행'이라 단정하지 않는다 — 이 창/이 필터에서 관측되지 않았다는 사실만 남긴다.
    out["catalog_not_observed"] = sorted(known - set(found))
    out["published_not_in_catalog"] = sorted(set(found) - known)
    out["absence_interpretation"] = (
        "catalog_not_observed 는 '미발행 확정'이 아니다. ListMetrics 는 최근 기간에 데이터가 "
        "있었던 메트릭만 돌려주고, 차원 필터·절삭·권한에 따라 빠질 수 있다. 미지원 결론은 "
        "노드 타입/엔진 버전/기능 활성 여부와 함께 판단해야 한다.")
    if truncated:
        out["absence_warning"] = ("결과가 절삭되어 catalog_not_observed 는 불완전하다 "
                                  "(max_metrics 를 올리거나 cache_cluster_id 로 좁힌다).")
    return out


_CLUSTER_DIMS = ("CacheClusterId",)
_NODE_DIMS = ("CacheClusterId", "CacheNodeId")


def _discover_dimension_sets(cw, cache_cluster_id):
    """ListMetrics 로 '이 대상이 실제로 어떤 차원으로 발행 중인지'를 확인한다.

    CacheClusterId 단독 차원으로만 조회하면, CacheClusterId+CacheNodeId 로만 발행되는
    노드 계층 지표는 값이 비어 결측으로 오진된다(혹은 다른 차원 조합과 섞여 집계처럼 읽힌다).
    실패/절삭은 성공으로 위장하지 않고 resolution 상태로 남긴다.
    """
    observed = {}
    meta = {"status": "ok", "api_calls": 0, "pages": 0, "truncated": False}
    try:
        paginator = cw.get_paginator("list_metrics")
        for page in paginator.paginate(
                Namespace=NAMESPACE,
                Dimensions=[{"Name": "CacheClusterId", "Value": cache_cluster_id}]):
            meta["pages"] += 1
            meta["api_calls"] += 1
            for metric in page.get("Metrics", []):
                name = metric.get("MetricName", "")
                dims = tuple(sorted(d.get("Name", "") for d in metric.get("Dimensions", [])))
                observed.setdefault(name, set()).add(dims)
            if meta["pages"] >= _MAX_DISCOVERY_PAGES:
                meta["truncated"] = True
                meta["status"] = "partial"
                break
    except Exception as exc:
        err = _error_entry(exc)
        meta["status"] = err["status"]
        meta["error"] = err.get("error")
        if err.get("error_code"):
            meta["error_code"] = err["error_code"]
        meta["note"] = ("차원 확인 실패 — 카탈로그 기본 차원(CacheClusterId)으로 조회하고 "
                        "'정확한 차원으로 조회했다'고 주장하지 않는다.")
    return observed, meta


@tool
def get_elasticache_cloudwatch_metrics(
    cache_cluster_id: str,
    period_minutes: int = 30,
    metric_groups: str = "core",
    resolve_dimensions: bool = True,
) -> dict:
    """
    ElastiCache의 CloudWatch 메트릭을 조회합니다 (GetMetricData 일괄 조회).

    metric_groups 로 수집 범위를 고릅니다(콤마 구분, "all" 가능).
    기본 "core": CPUUtilization / EngineCPUUtilization(평균+최대) / CurrConnections /
    NewConnections / CacheHits·Misses / Evictions / Reclaimed / BytesUsedForCache /
    DatabaseMemoryUsagePercentage / CurrItems / ReplicationLag / NetworkBytesIn·Out /
    명령군 카운터 / CommandLatency.
    옵트인 그룹:
      - host: FreeableMemory / SwapUsage / 패킷 수 (호스트 계층 — INFO 로 볼 수 없음)
      - network_allowance: 네트워크 대역폭·conntrack·PPS 허용량 초과 카운터
      - memory: 단편화율 / evict 대상 비율 / 휘발성 키 / DB0 평균 TTL / 활성 디프래그
      - replication: 복제 바이트 / 글로벌 데이터스토어 지연 / 링크 상태 / BGSAVE 진행
      - auth: 인증·키/명령 인가 거부
      - latency: 명령군별 지연(13종, 쿼리 수 큼)
      - commands: 명령군별 호출량(9종)
      - data_tiering: 디스크 I/O (r6gd 전용, 비티어링 노드에서는 미발행이 정상)
      - keyspace: KeysTracked

    resolve_dimensions=True 면 ListMetrics 로 이 대상의 실제 차원 조합을 확인해, 노드 차원
    (CacheClusterId+CacheNodeId)으로만 발행되는 지표를 CacheClusterId 단독으로 조회해
    '결측'으로 오진하거나 집계처럼 읽히게 만드는 일을 막습니다(해당 지표는
    requires_node_dimension 으로 표시되고 get_elasticache_node_metrics 로 넘깁니다).

    각 항목은 status(ok/no_data/error/access_denied/invalid_data)와 datapoints/
    expected_datapoints/covered_seconds/partial 을 함께 돌려줍니다 — 결측을 0 으로 바꾸지 않습니다.
    """
    invalid = _validate_id("cache_cluster_id", cache_cluster_id)
    if invalid:
        return invalid
    invalid = _validate_window(period_minutes)
    if invalid:
        return invalid
    groups, invalid = _resolve_groups(metric_groups, METRIC_GROUPS, _DEFAULT_GROUPS)
    if invalid:
        return invalid
    if not isinstance(resolve_dimensions, bool):
        return {"status": "invalid_argument", "invalid_parameter": "resolve_dimensions",
                "expected": "bool", "value": type(resolve_dimensions).__name__}

    cw = _get_cw_client()
    observed, dim_meta = ({}, {"status": "skipped", "api_calls": 0, "pages": 0,
                               "note": "resolve_dimensions=False — 카탈로그 기본 차원으로 조회했다."})
    if resolve_dimensions:
        observed, dim_meta = _discover_dimension_sets(cw, cache_cluster_id)
    exact = bool(observed) and dim_meta.get("status") in ("ok", "partial")

    dims = [{"Name": "CacheClusterId", "Value": cache_cluster_id}]
    queries, units, seen = [], {}, set()
    skipped, deferred = [], {}
    unverified = []
    for group in groups:
        for key, metric_name, unit, stat in METRIC_GROUPS[group]:
            if key in seen:
                continue
            sets = observed.get(metric_name)
            if exact and sets is not None and _CLUSTER_DIMS not in sets:
                # 이 대상은 이 지표를 클러스터 단독 차원으로 발행하지 않는다.
                seen.add(key)
                requires_node = _NODE_DIMS in sets
                deferred[key] = {
                    "value": None,
                    "status": "requires_node_dimension" if requires_node
                              else "requires_other_dimension",
                    "metric_name": metric_name,
                    "statistic": stat,
                    "unit": unit,
                    "observed_dimension_sets": sorted(list(s) for s in sets),
                    "note": ("이 대상은 해당 지표를 CacheClusterId 단독 차원으로 발행하지 않는다. "
                             "단독 차원으로 조회하면 값이 비어 결측으로 오진되거나 다른 차원의 "
                             "집계처럼 읽힌다. "
                             + ("노드 단위 조회(get_elasticache_node_metrics)를 사용한다."
                                if requires_node
                                else "발행 차원을 list_elasticache_published_metrics 로 확인한다.")),
                }
                continue
            if len(queries) >= _MAX_QUERIES_TOTAL:
                skipped.append(key)
                continue
            seen.add(key)
            units[key] = unit
            if sets is None and exact:
                unverified.append(key)
            queries.append((key, metric_name, dims, stat))

    start, end = _window(period_minutes)
    results, api_calls, fetch_meta = _fetch(cw, queries, start, end, units)
    results.update(deferred)

    # Hit Ratio 계산 (결측≠0, 부분을 ok 로 승격하지 않음)
    results["CacheHitRatio"] = _cache_hit_ratio(results)
    if "network_allowance" in groups:
        rollup = _allowance_rollup(results)
        if rollup:
            results["NetworkAllowanceExceededTotal"] = rollup

    requested_entries = [v for k, v in results.items() if k in seen]
    summary = _summarize({k: v for k, v in results.items() if k in seen})
    extra_partial = bool(skipped or fetch_meta.get("page_limit_reached")
                         or fetch_meta.get("api_budget_exhausted")
                         or fetch_meta.get("token_not_advancing")
                         or dim_meta.get("truncated"))
    derived = [results["CacheHitRatio"], results.get("NetworkAllowanceExceededTotal")]
    status = _roll_status(requested_entries + [d for d in derived if isinstance(d, dict)],
                          extra_partial=extra_partial)
    return {
        "cache_cluster_id": cache_cluster_id,
        "period_minutes": period_minutes,
        "requested_groups": groups,
        "metrics": results,
        "summary": summary,
        "observation": _observation(start, end),
        "cost": {"queries": len(queries), "api_calls": api_calls,
                 "queries_per_api_call": _MAX_QUERIES_PER_CALL,
                 "discovery_api_calls": dim_meta.get("api_calls", 0),
                 "total_api_calls": api_calls + dim_meta.get("api_calls", 0),
                 "api_call_limit_per_fetch": _MAX_API_CALLS_PER_FETCH,
                 "pages": fetch_meta.get("pages", 0),
                 "local_max_per_tool_call": {
                     "get_metric_data_calls": _MAX_API_CALLS_PER_FETCH,
                     "queries_total": _MAX_QUERIES_TOTAL,
                     "queries_per_get_metric_data": _MAX_QUERIES_PER_CALL,
                     "pages_per_chunk": _MAX_PAGES_PER_CHUNK,
                     "discovery_pages_per_list": _MAX_PAGES_PER_LIST},
                 "note": ("api_calls/discovery_api_calls 는 이 호출 1회의 실제 SDK 호출 수다. "
                          "계정/리전 단위 누적 예산은 측정하지 않는다 — 프로세스·파드 간 공유 "
                          "카운터가 없어 전역 누적치를 만들어 보고하지 않는다. botocore 재시도"
                          "(max_attempts=%d)는 SDK 계층에서 일어나므로 실제 HTTP 요청 수는 이 "
                          "값보다 클 수 있다." % _MAX_ATTEMPTS)},
        "dimension_resolution": {
            "status": dim_meta.get("status"),
            "exact_dimensions_used": exact,
            "observed_metrics": len(observed),
            "deferred_to_node_tool": sorted(k for k, v in deferred.items()
                                            if v["status"] == "requires_node_dimension"),
            "deferred_other_dimension": sorted(k for k, v in deferred.items()
                                               if v["status"] == "requires_other_dimension"),
            "unverified_metrics": sorted(unverified),
            "error": dim_meta.get("error"),
            "note": dim_meta.get("note", ""),
            "pages": dim_meta.get("pages", 0),
            "truncated": bool(dim_meta.get("truncated")),
        },
        "fetch_limits": {k: fetch_meta.get(k) for k in
                         ("page_limit_reached", "api_budget_exhausted", "token_not_advancing",
                          "warnings", "chunks")},
        "truncated_keys": skipped,
        "data_status": _data_status(requested_entries),
        "coverage": _coverage_status(requested_entries),
        "status": status,
    }


def _resolve_node_ids(ec, cache_cluster_id, cache, meta):
    """노드 차원 값을 메타데이터에서만 확정한다.

    교정(2026-10-25): 이전 구현은 CacheNodeId 결측 시 "0001" 을 추측해 넣었다.
    노드가 여럿인 클러스터나 노드 ID 체계가 다른 대상에서는 존재하지 않는 차원 조합을
    조회하게 되고, CloudWatch 는 그것을 오류가 아니라 '데이터 없음'으로 돌려주므로
    "노드가 조용하다"는 오진이 된다. 추측하지 않고 DescribeCacheClusters 로 확인하며,
    끝까지 확인되지 않으면 조회하지 않고 미확정으로 공시한다.
    """
    if cache_cluster_id in cache:
        return cache[cache_cluster_id]
    node_ids, source, error = [], "unresolved", None
    try:
        pages = ec.get_paginator("describe_cache_clusters").paginate(
            CacheClusterId=cache_cluster_id, ShowCacheNodeInfo=True)
        page_count = 0
        for page in pages:
            page_count += 1
            meta["api_calls"] += 1
            for cluster in page.get("CacheClusters", []):
                if cluster.get("CacheClusterId") != cache_cluster_id:
                    continue
                for node in cluster.get("CacheNodes", []):
                    nid = node.get("CacheNodeId")
                    if nid and nid not in node_ids:
                        node_ids.append(nid)
            if page_count >= _MAX_DISCOVERY_PAGES:
                meta["truncated"] = True
                break
        if node_ids:
            source = "describe_cache_clusters"
    except Exception as exc:
        entry = _error_entry(exc)
        error = entry.get("error") or entry.get("status")
        meta["status"] = entry["status"]
        source = "lookup_failed"
    resolved = {"node_ids": node_ids, "source": source, "error": error}
    cache[cache_cluster_id] = resolved
    return resolved


@tool
def get_elasticache_node_metrics(
    replication_group_id: str,
    period_minutes: int = 30,
    metric_groups: str = "node_core",
    max_nodes: int = 30,
) -> dict:
    """
    ElastiCache Replication Group의 노드별 메트릭을 조회합니다.
    Primary/Replica 간 불균형, 특정 노드 편중, 노드별 복제 지연 감지에 활용합니다.

    노드 1개 CPU 만 보던 이전 구현과 달리 노드별 핵심 지표 집합(node_core)을 한 번의
    GetMetricData 묶음으로 조회하고, 역할/AZ/노드 ID 와 함께 결측·오류를 구분해 돌려줍니다.
    metric_groups 에 node_network_allowance / node_host 를 더하면 호스트·네트워크 허용량까지
    노드 단위로 비교할 수 있습니다(쿼리 수 증가 — 옵트인).
    노드 차원 값은 메타데이터에서만 확정하며, 확인되지 않으면 추측해 조회하지 않습니다.
    """
    invalid = _validate_id("replication_group_id", replication_group_id)
    if invalid:
        return invalid
    invalid = _validate_window(period_minutes)
    if invalid:
        return invalid
    groups, invalid = _resolve_groups(metric_groups, _NODE_GROUPS, "node_core")
    if invalid:
        return invalid
    if not isinstance(max_nodes, int) or isinstance(max_nodes, bool) or max_nodes < 1:
        return {"status": "invalid_argument", "invalid_parameter": "max_nodes",
                "expected": "1 이상의 정수", "value": max_nodes}
    node_cap = min(max_nodes, _MAX_NODES_PER_CALL)

    ec = _get_ec_client()
    cw = _get_cw_client()
    start, end = _window(period_minutes)

    try:
        resp = ec.describe_replication_groups(ReplicationGroupId=replication_group_id)
        rg = (resp.get("ReplicationGroups") or [{}])[0]
    except Exception as e:
        out = _error_entry(e)
        out["replication_group_id"] = replication_group_id
        return out

    members = []
    for ng in rg.get("NodeGroups", []):
        for member in ng.get("NodeGroupMembers", []):
            members.append((ng.get("NodeGroupId", ""), member))
    node_total = len(members)
    truncated_nodes = node_total > node_cap
    members = members[:node_cap]

    spec, spec_keys = [], set()
    for name in groups:
        for key, metric_name, unit, stat in _NODE_GROUPS[name]:
            if key in spec_keys:
                continue
            spec_keys.add(key)
            spec.append((key, metric_name, unit, stat))

    queries, units = [], {}
    node_rows = []
    node_id_cache = {}
    dim_meta = {"api_calls": 0, "status": "ok", "truncated": False}
    unresolved_targets, unresolved_nodes = [], []
    for node_group_id, member in members:
        cache_cluster_id = member.get("CacheClusterId", "")
        base = {
            "cache_cluster_id": cache_cluster_id,
            "node_group_id": node_group_id,
            "role": member.get("CurrentRole", "unknown"),
            "availability_zone": member.get("PreferredAvailabilityZone", ""),
            "read_endpoint": (member.get("ReadEndpoint") or {}).get("Address", ""),
        }
        if not cache_cluster_id:
            # 식별자가 없으면 CloudWatch 는 '데이터 없음'을 돌려주므로 조회 자체를 하지 않는다.
            row = dict(base)
            row["cache_node_id"] = None
            row["metrics"] = {}
            row["status"] = "unresolved_target"
            row["note"] = "DescribeReplicationGroups 응답에 CacheClusterId 가 없어 조회하지 않았다."
            row["engine_cpu_avg"] = None
            unresolved_targets.append(node_group_id)
            node_rows.append(row)
            continue

        declared = member.get("CacheNodeId")
        if isinstance(declared, str) and declared:
            node_ids, node_source, node_error = [declared], "node_group_member", None
        else:
            resolved = _resolve_node_ids(ec, cache_cluster_id, node_id_cache, dim_meta)
            node_ids = list(resolved["node_ids"])
            node_source, node_error = resolved["source"], resolved["error"]

        if not node_ids:
            row = dict(base)
            row["cache_node_id"] = None
            row["metrics"] = {}
            row["status"] = "unresolved_node_dimension"
            row["node_id_source"] = node_source
            if node_error:
                row["error"] = node_error
            row["engine_cpu_avg"] = None
            row["note"] = ("노드 차원(CacheNodeId)을 메타데이터에서 확정하지 못해 조회하지 않았다. "
                           "\"0001\" 같은 기본값을 추측해 조회하면 존재하지 않는 차원 조합이 "
                           "'데이터 없음'으로 돌아와 노드가 정상/무활동인 것으로 오진된다. "
                           "DescribeCacheClusters(ShowCacheNodeInfo) 권한을 확인한다.")
            unresolved_nodes.append(cache_cluster_id)
            node_rows.append(row)
            continue

        for node_id in node_ids:
            row = dict(base)
            row["cache_node_id"] = node_id
            row["node_id_source"] = node_source
            row["metrics"] = {}
            if len(node_ids) > 1:
                row["expanded_from_metadata"] = True
            dims = [{"Name": "CacheClusterId", "Value": cache_cluster_id},
                    {"Name": "CacheNodeId", "Value": node_id}]
            row["dimensions"] = {"CacheClusterId": cache_cluster_id, "CacheNodeId": node_id}
            for key, metric_name, unit, stat in spec:
                if len(queries) >= _MAX_QUERIES_TOTAL:
                    row["truncated"] = True
                    continue
                # 쿼리 키에 노드 ID 가 없으면 같은 클러스터의 다른 노드 결과와 섞인다.
                qkey = "%s|%s|%s" % (cache_cluster_id, node_id, key)
                units[qkey] = unit
                queries.append((qkey, metric_name, dims, stat))
            node_rows.append(row)

    if queries:
        results, api_calls, fetch_meta = _fetch(cw, queries, start, end, units)
    else:
        results, api_calls, fetch_meta = {}, 0, {"pages": 0, "chunks": 0, "warnings": []}

    for row in node_rows:
        if row.get("status") in ("unresolved_target", "unresolved_node_dimension"):
            continue
        for key, _metric_name, _unit, _stat in spec:
            entry = results.get("%s|%s|%s" % (row["cache_cluster_id"], row["cache_node_id"], key))
            if entry is not None:
                row["metrics"][key] = entry
        row["summary"] = _summarize(row["metrics"])
        entries = list(row["metrics"].values())
        row["status"] = _roll_status(entries, extra_partial=bool(row.get("truncated")))
        if row["status"] == "ok" and not row["summary"]["ok"]:
            # 전 항목이 결측이면 '정상'이 아니라 데이터 없음으로 남긴다.
            row["status"] = "no_data"
        row["data_status"] = _data_status(entries)
        row["coverage"] = _coverage_status(entries)
        # 기존 호출부 호환: 단일 CPU 평균 키를 유지한다(결측은 None — 0 으로 바꾸지 않는다).
        cpu = row["metrics"].get("EngineCPUUtilization", {})
        row["engine_cpu_avg"] = cpu.get("value") if isinstance(cpu, dict) else None

    roles = {}
    for row in node_rows:
        role = row.get("role", "unknown")
        roles[role] = roles.get(role, 0) + 1

    extra_partial = bool(truncated_nodes or dim_meta.get("truncated")
                         or fetch_meta.get("page_limit_reached")
                         or fetch_meta.get("api_budget_exhausted")
                         or fetch_meta.get("token_not_advancing"))
    status = _roll_status(node_rows, extra_partial=extra_partial)
    return {
        "replication_group_id": replication_group_id,
        "cluster_enabled": bool(rg.get("ClusterEnabled")),
        "engine": rg.get("Engine", ""),
        "automatic_failover": rg.get("AutomaticFailover", ""),
        "nodes": node_rows,
        "count": len(node_rows),
        "node_total": node_total,
        "roles": roles,
        "requested_groups": groups,
        "period_minutes": period_minutes,
        "observation": _observation(start, end),
        "cost": {"queries": len(queries), "api_calls": api_calls, "nodes_limit": node_cap,
                 "node_lookup_api_calls": dim_meta.get("api_calls", 0),
                 "total_api_calls": api_calls + dim_meta.get("api_calls", 0),
                 "api_call_limit_per_fetch": _MAX_API_CALLS_PER_FETCH,
                 "pages": fetch_meta.get("pages", 0),
                 "local_max_per_tool_call": {
                     "get_metric_data_calls": _MAX_API_CALLS_PER_FETCH,
                     "queries_total": _MAX_QUERIES_TOTAL,
                     "queries_per_get_metric_data": _MAX_QUERIES_PER_CALL,
                     "pages_per_chunk": _MAX_PAGES_PER_CHUNK,
                     "node_lookup_pages_per_list": _MAX_PAGES_PER_LIST,
                     "nodes_per_call": _MAX_NODES_PER_CALL},
                 "note": ("api_calls/node_lookup_api_calls 는 이 호출 1회의 실제 SDK 호출 수다. "
                          "계정/리전 단위 누적 예산은 측정하지 않는다(전역 공유 카운터 없음). "
                          "botocore 재시도(max_attempts=%d)는 SDK 계층에서 일어난다."
                          % _MAX_ATTEMPTS)},
        "node_dimension_resolution": {
            "status": dim_meta.get("status"),
            "lookup_api_calls": dim_meta.get("api_calls", 0),
            "unresolved_targets": unresolved_targets,
            "unresolved_node_dimension": unresolved_nodes,
            "guessed_defaults": False,
            "note": "CacheNodeId 는 메타데이터에서만 확정하며 기본값을 추측하지 않는다.",
        },
        "fetch_limits": {k: fetch_meta.get(k) for k in
                         ("page_limit_reached", "api_budget_exhausted", "token_not_advancing",
                          "warnings", "chunks")},
        "truncated_nodes": truncated_nodes,
        "data_status": _data_status(node_rows),
        "status": status,
    }


