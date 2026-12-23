"""
DynamoDB Diagnostic Tools (CloudWatch 전용)

DynamoDB 는 엔진 직접 접속/Exporter 가 없으므로 CloudWatch 가 유일한 지표 소스다.
이 모듈은 AWS 공식 "DynamoDB Metrics and dimensions" 문서의 차원(Dimensions)/
유효 통계(Valid Statistics) 계약을 그대로 따른다. 차원 조합이 틀리면 CloudWatch 는
에러가 아니라 "데이터 없음"을 돌려주므로, 잘못된 조합은 0 이 아니라 결측으로 조용히
오진을 만든다. 따라서 메트릭별 차원 집합을 분리해 선언한다.

핵심 계약(공식 문서 근거):
- UserErrors        : 차원 없음(계정+리전 집계). 테이블 차원으로 조회 불가.
- SystemErrors      : TableName+Operation 만 발행(TableName 단독은 영구 결측).
- ThrottledRequests : TableName+Operation.
- ReturnedBytes / ReturnedRecordsCount : Operation+StreamLabel+TableName (Streams GetRecords).
- ReturnedItemCount : TableName+Operation (Query/Scan/ExecuteStatement).
- AgeOfOldestUnreplicatedRecord 등 : TableName+DelegatedOperation (Kinesis CDC 위임 작업).
- ReplicationLatency / PendingReplicationCount : TableName+ReceivingRegion (글로벌 테이블).

비용: CloudWatch 조회 API 는 온디맨드 호출도 과금 대상이다(ListMetrics 요청 과금 +
GetMetricData 는 요청 메트릭 수 기준 과금). 이 모듈은 메트릭별 개별 호출 대신
ListMetrics 로 실제 발행 중인 차원 조합만 확인한 뒤 GetMetricData 로 일괄 조회해
호출 수를 줄이지만, 무과금은 아니다.

참고:
- https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html
- https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Monitoring-metrics-with-Amazon-CloudWatch.html
"""

import os
import re
import hashlib
from itertools import islice
from botocore.config import Config
from tools.cloudwatch_integrity import finite
from tools.dynamodb_decision_evidence import encryption_context, encryption_decision, successful_request_summary
from datetime import datetime, timedelta, timezone

import boto3
from strands import tool

NAMESPACE = "AWS/DynamoDB"

# 1분 간격으로 집계되는 메트릭(공식 문서 Note). 그 외는 5분 간격이므로 period 를 분리한다.
_ONE_MINUTE_METRICS = frozenset({
    "ConditionalCheckFailedRequests", "ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits",
    "ReadAccountLimitThrottleEvents", "ReadKeyRangeThroughputThrottleEvents",
    "ReadMaxOnDemandThroughputThrottleEvents", "ReadProvisionedThroughputThrottleEvents",
    "ReadThrottleEvents", "ReturnedBytes", "ReturnedItemCount", "ReturnedRecordsCount",
    "SuccessfulRequestLatency", "SystemErrors", "TimeToLiveDeletedItemCount",
    "ThrottledRequests", "TransactionConflict", "UserErrors",
    "WriteAccountLimitThrottleEvents", "WriteKeyRangeThroughputThrottleEvents",
    "WriteMaxOnDemandThroughputThrottleEvents", "WriteProvisionedThroughputThrottleEvents",
    "WriteThrottleEvents", "FaultInjectionServiceInducedErrors",
})

# (통계, 단위) — 통계는 공식 "Valid Statistics" 에 있는 것만 사용한다.
_TABLE_METRICS = {
    "ConsumedReadCapacityUnits": (("Sum",), "Count"),
    "ConsumedWriteCapacityUnits": (("Sum",), "Count"),
    "ProvisionedReadCapacityUnits": (("Average",), "Count"),
    "ProvisionedWriteCapacityUnits": (("Average",), "Count"),
    "OnDemandMaxReadRequestUnits": (("Maximum",), "Count"),
    "OnDemandMaxWriteRequestUnits": (("Maximum",), "Count"),
    "ReadThrottleEvents": (("Sum",), "Count"),
    "WriteThrottleEvents": (("Sum",), "Count"),
    "ReadProvisionedThroughputThrottleEvents": (("Sum",), "Count"),
    "WriteProvisionedThroughputThrottleEvents": (("Sum",), "Count"),
    "ReadKeyRangeThroughputThrottleEvents": (("Sum",), "Count"),
    "WriteKeyRangeThroughputThrottleEvents": (("Sum",), "Count"),
    "ReadMaxOnDemandThroughputThrottleEvents": (("Sum",), "Count"),
    "WriteMaxOnDemandThroughputThrottleEvents": (("Sum",), "Count"),
    "ReadAccountLimitThrottleEvents": (("Sum",), "Count"),
    "WriteAccountLimitThrottleEvents": (("Sum",), "Count"),
    "ConditionalCheckFailedRequests": (("Sum",), "Count"),
    "TransactionConflict": (("Sum",), "Count"),
    "TimeToLiveDeletedItemCount": (("Sum",), "Count"),
}
_OPERATION_METRICS = {
    "ThrottledRequests": (("Sum",), "Count"),
    "SystemErrors": (("Sum",), "Count"),
    # 공식 문서: AWS FIS 실험이 주입한 모의 500 오류. SystemErrors 의 부분집합이므로
    # 둘을 더하면 이중 계상이다. ListMetrics 에 조합이 없으면 조회하지 않는다(FIS 미사용 환경).
    "FaultInjectionServiceInducedErrors": (("Sum",), "Count"),
    "ReturnedItemCount": (("Sum",), "Count"),
    "SuccessfulRequestLatency": (("Average", "p99", "Sum", "SampleCount"), "Milliseconds"),
}
_STREAM_METRICS = {
    "ReturnedRecordsCount": (("Sum",), "Count"),
    "ReturnedBytes": (("Sum",), "Bytes"),
    "SuccessfulRequestLatency": (("Average", "p99"), "Milliseconds"),
}
_GSI_METRICS = {
    "ConsumedReadCapacityUnits": (("Sum",), "Count"),
    "ConsumedWriteCapacityUnits": (("Sum",), "Count"),
    "ProvisionedReadCapacityUnits": (("Average",), "Count"),
    "ProvisionedWriteCapacityUnits": (("Average",), "Count"),
    "OnDemandMaxReadRequestUnits": (("Maximum",), "Count"),
    "OnDemandMaxWriteRequestUnits": (("Maximum",), "Count"),
    "ReadThrottleEvents": (("Sum",), "Count"),
    "WriteThrottleEvents": (("Sum",), "Count"),
    "ReadProvisionedThroughputThrottleEvents": (("Sum",), "Count"),
    "WriteProvisionedThroughputThrottleEvents": (("Sum",), "Count"),
    "ReadKeyRangeThroughputThrottleEvents": (("Sum",), "Count"),
    "WriteKeyRangeThroughputThrottleEvents": (("Sum",), "Count"),
    "ReadMaxOnDemandThroughputThrottleEvents": (("Sum",), "Count"),
    "WriteMaxOnDemandThroughputThrottleEvents": (("Sum",), "Count"),
    "ReadAccountLimitThrottleEvents": (("Sum",), "Count"),
    "OnlineIndexPercentageProgress": (("Maximum",), "Percent"),
}
# 계정+리전 단위(차원 없음). 테이블 차원으로 조회하면 영구 결측이다.
_ACCOUNT_METRICS = {
    "UserErrors": (("Sum",), "Count"),
    "AccountMaxReads": (("Maximum",), "Count"),
    "AccountMaxWrites": (("Maximum",), "Count"),
    "AccountMaxTableLevelReads": (("Maximum",), "Count"),
    "AccountMaxTableLevelWrites": (("Maximum",), "Count"),
    "AccountProvisionedReadCapacityUtilization": (("Average", "Maximum"), "Percent"),
    "AccountProvisionedWriteCapacityUtilization": (("Average", "Maximum"), "Percent"),
    "MaxProvisionedTableReadCapacityUtilization": (("Average", "Maximum"), "Percent"),
    "MaxProvisionedTableWriteCapacityUtilization": (("Average", "Maximum"), "Percent"),
}
_GLOBAL_TABLE_METRICS = {
    "ReplicationLatency": (("Average", "Maximum"), "Milliseconds"),
    "PendingReplicationCount": (("Average", "Sum"), "Count"),
}
# DelegatedOperation 차원은 "DynamoDB 가 사용자를 대신해 수행하는 작업"(Kinesis Data Streams
# 변경 데이터 캡처)에만 쓰인다. 글로벌 테이블 복제나 DynamoDB Streams 와 혼동하면 안 된다.
_DELEGATED_METRICS = {
    "AgeOfOldestUnreplicatedRecord": (("Maximum", "Average"), "Milliseconds"),
    "ThrottledPutRecordCount": (("Maximum", "SampleCount"), "Count"),
    "FailedToReplicateRecordCount": (("Sum",), "Count"),
    "ConsumedChangeDataCaptureUnits": (("Average", "Maximum"), "Count"),
}

# ConsumedWriteCapacityUnits 는 Source 차원(Customer / GlobalTable)으로도 발행되어 고객 쓰기와
# 글로벌 테이블 복제 유입 쓰기를 분리할 수 있다. 발행 여부가 글로벌 테이블 구성에 의존하므로
# ListMetrics 로 확인된 조합만 조회한다.
_SOURCE_METRICS = {
    "ConsumedWriteCapacityUnits": (("Sum",), "Count"),
}
# 벡터 인덱스(TableName+VectorIndexName). 벡터 인덱스를 쓰지 않는 테이블에서는 미발행이므로
# ListMetrics 로 확인된 조합만 조회한다. 5분 집계 지표다.
_VECTOR_METRICS = {
    "VectorSearchRequestBytes": (("Sum", "Maximum"), "Bytes"),
    "VectorWriteRequestBytes": (("Sum", "Maximum"), "Bytes"),
}
# 공식 페이지 "Usage metrics" 절 지표(차원 없음). 이 페이지는 네임스페이스를 명시하지 않아
# AWS/DynamoDB 발행 여부를 ListMetrics 로 먼저 확인하고, 없으면 AWS/Usage 가능성을 알린다.
_ACCOUNT_USAGE_METRICS = {
    "AccountProvisionedReadCapacityUnits": (("Maximum", "Average"), "Count"),
    "AccountProvisionedWriteCapacityUnits": (("Maximum", "Average"), "Count"),
    "TableCount": (("Maximum",), "Count"),
}

# 공식 문서상 지금은 항상 0 을 보고하는 메트릭(과거 GSI 빌드 지표). 오진 방지용 주석 대상.
_ALWAYS_ZERO_NOTE = {
    "OnlineIndexConsumedWriteCapacity": "AWS 공식 문서: 인덱스 빌드 중에도 0 으로 보고됨(과거 지표). 수집해도 진단 가치 없음.",
    "OnlineIndexThrottleEvents": "AWS 공식 문서: 인덱스 빌드 중에도 0 으로 보고됨(과거 지표). 수집해도 진단 가치 없음.",
}

_MAX_PAGES = 10
_MAX_POINTS = 1440
_MAX_ROWS_PER_PAGE = 1000
_AWS_CONFIG = Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 2, "mode": "standard"})
_MAX_DIMENSION_COMBOS = 40
_MAX_QUERIES_PER_CALL = 500
# DescribeTable 로 열거한 GSI 중 한 호출에서 조회할 상한. 초과분은 truncated 로 공시한다.
_MAX_GSI_PER_CALL = 10
_MAX_TABLES_PER_CALL = 50
_MAX_TABLES_CAP = 200
_MIN_WINDOW_MINUTES, _MAX_WINDOW_MINUTES = 1, 1440

# 공식 제약: 테이블/인덱스 이름은 3~255 자, [a-zA-Z0-9_.-] 만 허용된다. 잘못된 이름으로 CloudWatch 를
# 조회하면 에러가 아니라 "데이터 없음"이 돌아와 결측으로 조용히 오진되므로 호출 전에 막는다.
_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_.\-]{3,255}$")


def _safe_code(code):
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", code) else None


def _aws_error_code(exc):
    """botocore ClientError 의 Error.Code 를 꺼낸다(권한 거부와 미존재를 구분하기 위함)."""
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    code = error.get("Code") if isinstance(error, dict) else None
    return _safe_code(code)


_ACCESS_DENIED_CODES = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation",
                        "AuthFailure", "MissingAuthenticationToken", "InvalidClientTokenId",
                        "InvalidSignatureException", "ExpiredTokenException"}


def _permission_state(exc, permissions):
    """Report a blocked call as unavailable with the exact IAM action an operator must grant.

    The collector never widens a policy and never reads a denial as a zero or as a disabled
    feature; the dependent recommendation stays blocked until the permission is granted.
    """
    denied = _aws_error_code(exc) in _ACCESS_DENIED_CODES
    return {"collection_state": "unavailable_missing_permission" if denied else "unavailable_call_failed",
            "required_permission": list(permissions),
            "action_blocked": True,
            "permission_note": ("권한이 없어 수집되지 않았다 — 결측을 0/비활성으로 해석하지 않으며, "
                                "이 데이터에 의존하는 권고는 권한 부여 전까지 차단 상태다."
                                if denied else
                                "호출이 실패했다 — 권한 거부로 단정하지 않고 미수집으로 보고한다.")}


_OPTIONAL_TARGETS = ("index_name",)


def _validate_target(**names):
    """table/index 이름을 공식 제약으로 검사한다. 위반 시 조회하지 않고 구조화 오류를 돌려준다."""
    for kind, value in names.items():
        if value is None and kind in _OPTIONAL_TARGETS:
            continue
        if not isinstance(value, str) or not _NAME_PATTERN.fullmatch(value):
            return {
                "status": "invalid_target",
                "invalid_parameter": kind,
                "value": value if isinstance(value, str) else type(value).__name__,
                "expected": "공식 제약 [a-zA-Z0-9_.-]{3,255}",
                "note": ("대상 이름이 공식 제약과 달라 조회를 수행하지 않았다. CloudWatch 는 잘못된 차원 "
                         "값에 에러가 아니라 '데이터 없음'을 돌려주므로 그대로 조회하면 결측으로 오진된다."),
            }
    return None


def _validate_window(period_minutes):
    if (not isinstance(period_minutes, int) or isinstance(period_minutes, bool)
            or not _MIN_WINDOW_MINUTES <= period_minutes <= _MAX_WINDOW_MINUTES):
        return {"status": "invalid_argument", "invalid_parameter": "period_minutes",
                "expected": "%d..%d 분(정수)" % (_MIN_WINDOW_MINUTES, _MAX_WINDOW_MINUTES),
                "value": period_minutes if isinstance(period_minutes, int) else type(period_minutes).__name__}
    return None


def _observation(start, end):
    """관측 창의 시작/종료와 비원자성을 결과에 남긴다(값만 보면 어느 구간인지 알 수 없다)."""
    return {
        "window_start_utc": start.isoformat(),
        "window_end_utc": end.isoformat(),
        "window_seconds": int((end - start).total_seconds()),
        "region": os.getenv("AWS_REGION", "ap-northeast-2"),
        "collected_at_utc": datetime.now(timezone.utc).isoformat(),
        "atomicity": ("차원 탐색(ListMetrics)과 값 조회(GetMetricData)는 서로 다른 시점의 호출이므로 "
                      "동일 순간의 원자적 snapshot 이 아니다. 탐색 이후 생성된 차원 조합은 이 결과에 없다."),
    }


def _summary_status(*trees):
    states = []
    degraded = []
    def visit(value):
        if isinstance(value, dict):
            if value.get('status'):
                states.append(str(value['status']).lower())
            if value.get('truncated') or value.get('partial') or value.get('issues'):
                degraded.append(True)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    for tree in trees:
        visit(tree)
    bad = {'partial', 'error', 'discovery_error', 'unavailable', 'unknown', 'provisioned_metric_missing'}
    if 'partial' in states:
        return 'partial'
    if any(x in bad for x in states) or degraded:
        return 'partial' if 'ok' in states else 'error'
    if 'no_data' in states and 'ok' in states:
        return 'partial'
    return 'ok' if 'ok' in states else 'no_data'


def _point_in_time(note=None):
    out = {"collected_at_utc": datetime.now(timezone.utc).isoformat(),
           "region": os.getenv("AWS_REGION", "ap-northeast-2")}
    if note:
        out["note"] = note
    return out


def _discover_combos(cw, metric_name, dimension_filter, required_names):
    """ListMetrics 결과와 전수성 메타데이터를 함께 돌려준다.

    권한 거부/스로틀 같은 실패를 "조합 없음"(정상 미발행)과 같은 취급하면 결측을 미적용으로
    오진한다. 실패는 status=error 로, 상한 도달은 truncated 로 구분해 공시한다.
    """
    try:
        combos = _list_dimension_combos(cw, metric_name, dimension_filter, required_names)
    except Exception as exc:
        return [], {"status": "error", "error": type(exc).__name__,
                    "error_code": _aws_error_code(exc), "dimensions": list(required_names),
                    "list_metrics_pages": None,
                    "note": ("ListMetrics 실패 — 차원 조합 미확인이며 '미발행(해당 없음)' 이 아니다. "
                             "권한(cloudwatch:ListMetrics) 또는 스로틀을 확인해야 한다.")}
    meta = {"status": "ok" if combos else "not_published", "dimensions": list(required_names),
            "combos": len(combos), "cap": _MAX_DIMENSION_COMBOS,
            # 과금 공백을 닫기 위해 실제 ListMetrics 페이지(=API 호출) 수를 그대로 남긴다.
            "list_metrics_pages": combos.pages,
            "truncated": bool(getattr(combos, "issues", [])),
            "issues": getattr(combos, "issues", []),
            "discovery_complete": not bool(getattr(combos, "issues", [])),
            "applicability_confirmed": False}
    if meta["truncated"]:
        meta["status"] = "partial"
        meta["note"] = "차원 탐색이 불완전하다. issues를 확인하며 결과를 전수로 해석하지 않는다."
    return combos, meta


def _metadata_numbers(entry, fields, allow_unlimited=False):
    """Validate SDK integer metadata without float round trips or invented zeroes."""
    issues = []
    for key in fields:
        value = entry.get(key)
        if value is None:
            continue
        number = value if isinstance(value, int) and not isinstance(value, bool) else finite(value)
        minimum = -1 if allow_unlimited else 0
        if (number is None or number < minimum or number > 2**63 - 1
                or number != int(number)):
            entry[key] = None
            issues.append("INVALID_METADATA_NUMBER:" + key)
        else:
            entry[key] = int(number)
    if issues:
        entry["status"] = "partial"
        entry["issues"] = sorted(set(entry.get("issues", []) + issues))
    return entry


def _coverage(points, period, end):
    intervals = []
    for stamp in sorted(points):
        left = datetime.fromisoformat(stamp)
        right = min(left + timedelta(seconds=period), end)
        if intervals and left <= intervals[-1][1]:
            intervals[-1][1] = max(right, intervals[-1][1])
        else:
            intervals.append([left, right])
    seconds = sum((right-left).total_seconds() for left, right in intervals)
    signature = "|".join(left.isoformat()+"/"+right.isoformat() for left, right in intervals)
    return seconds, hashlib.sha256(signature.encode()).hexdigest()


def _warm_throughput(raw, kind="table"):
    """DescribeTable metadata only; not an on-demand maximum or a no-throttle promise."""
    out = {"status": "unknown", "read_units_per_second": None,
           "write_units_per_second": None, "resource_status": None,
           "is_configured_maximum": False,
           "note": "Current warm metadata, not a configured maximum, SLA, or historic CW sample."}
    if not isinstance(raw, dict):
        return out
    for source, target in (("ReadUnitsPerSecond", "read_units_per_second"),
                           ("WriteUnitsPerSecond", "write_units_per_second")):
        value = raw.get(source)
        if type(value) is int and 1 <= value <= 2**63 - 1:
            out[target] = value
    states = {"CREATING", "UPDATING", "DELETING", "ACTIVE"}
    if kind == "table":
        states |= {"INACCESSIBLE_ENCRYPTION_CREDENTIALS", "ARCHIVING", "ARCHIVED", "REPLICATION_NOT_AUTHORIZED"}
    state = raw.get("Status")
    if isinstance(state, str) and state in states:
        out["resource_status"] = state
    present = sum(out[key] is not None for key in ("read_units_per_second", "write_units_per_second", "resource_status"))
    out["status"] = "ok" if present == 3 else ("partial" if present else "unknown")
    return out


def _projection_metadata(raw):
    """Count configured INCLUDE attributes, never expose their names or infer write cost."""
    out = {"status": "unknown", "projection_type": None,
           "non_key_attribute_count": None, "write_amplification_determined": False}
    if not isinstance(raw, dict):
        return out
    kind = raw.get("ProjectionType")
    if not isinstance(kind, str) or kind not in {"INCLUDE", "ALL", "KEYS_ONLY"}:
        return out
    out["projection_type"] = kind
    attrs = raw.get("NonKeyAttributes")
    if kind != "INCLUDE":
        out["status"] = "ok" if attrs is None else "unknown"
        out["non_key_attribute_count"] = 0 if kind == "KEYS_ONLY" and attrs is None else None
        out["count_basis"] = "keys_only" if kind == "KEYS_ONLY" else "all_item_attributes_not_enumerated"
        return out
    if (not isinstance(attrs, list) or not 1 <= len(attrs) <= 20
            or any(not isinstance(v, str) or not 1 <= len(v) <= 255 for v in attrs)
            or len(set(attrs)) != len(attrs)):
        return out
    out.update(status="ok", non_key_attribute_count=len(attrs), count_basis="configured_include_attributes")
    return out


def _replica_metadata(raw):
    """Current DescribeTable replica states, not historical health or replication causality."""
    out = {"status": "unknown", "replicas": [], "complete": False,
           "note": "Current configuration snapshot; ACTIVE does not prove zero lag or historical health."}
    if not isinstance(raw, list) or len(raw) > 200:
        return out
    states = {"CREATING", "CREATION_FAILED", "UPDATING", "DELETING", "ACTIVE",
              "REGION_DISABLED", "INACCESSIBLE_ENCRYPTION_CREDENTIALS", "ARCHIVING",
              "ARCHIVED", "REPLICATION_NOT_AUTHORIZED"}
    seen = set()
    issues = []
    for row in raw:
        if not isinstance(row, dict):
            issues.append("INVALID_REPLICA_ENTRY")
            continue
        region = row.get("RegionName")
        if not isinstance(region, str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+){1,4}-[0-9]{1,2}", region) or len(region) > 64:
            issues.append("INVALID_REPLICA_REGION")
            continue
        if region in seen:
            issues.append("DUPLICATE_REPLICA_REGION")
            for prior in out["replicas"]:
                if prior["region_name"] == region:
                    prior.update(status="unknown", replica_status=None)
            continue
        seen.add(region)
        state = row.get("ReplicaStatus")
        known = isinstance(state, str) and state in states
        out["replicas"].append({"region_name": region, "replica_status": state if known else None,
                                "status": "ok" if known else "unknown"})
        if not known:
            issues.append("UNKNOWN_REPLICA_STATE")
    out.update(status="partial" if issues else "ok", complete=not issues,
               issues=sorted(set(issues)), observed_entries=len(raw))
    return out


_VECTOR_DISTANCE_FUNCTIONS = {"COSINE", "DOT_PRODUCT", "EUCLIDEAN"}
_VECTOR_INDEX_STATES = {"CREATING", "UPDATING", "DELETING", "ACTIVE"}


def _vector_index_metadata(raw):
    """DescribeTable 의 VectorIndexes 구성값만 정리한다(같은 응답, 추가 호출/권한 없음).

    VectorSearchRequestBytes 추세만으로는 '차원 수 증가' 와 '호출 빈도 증가' 가 분리되지 않는다.
    Dimensions/DistanceFunction 은 그 중 차원 축을 권위 있게 고정해 준다. 요청 수와 요청당
    반환 결과 수는 이 응답에 없으므로 unsupported_fields 로 남기고 추정하지 않는다.
    벡터 속성 이름과 검색 스키마 속성 이름은 노출하지 않고 개수만 센다.
    """
    # 벡터 인덱스가 없는 테이블에서 필드 자체가 생략되는 것이 정상이라 not_reported 는
    # 컨텍스트 status 를 저하시키지 않는다(결측과 '미설정 확인' 을 구분한다).
    out = {"status": "not_reported", "indexes": [], "complete": False, "index_count": None,
           "issues": [], "dimension_axis_determined": False,
           "unsupported_fields": ["search_request_count", "returned_results_per_request",
                                  "vector_attribute_name", "search_schema_attribute_names"],
           "note": ("구성 스냅샷이다. item_count/size_bytes 는 약 6시간 주기 근사치이며 요청 바이트 "
                    "시계열과 합산하거나 저장 용량 증설 근거로 쓰지 않는다. VectorIndexes 필드 부재는 "
                    "벡터 인덱스 미사용의 증거가 아니라 미보고다(배포된 SDK/API 버전 차이 포함).")}
    if raw is None:
        return out
    if not isinstance(raw, list) or len(raw) > 200:
        out.update(status="error", issues=["INVALID_VECTOR_INDEX_METADATA"])
        return out
    issues = []
    seen = set()
    for row in raw:
        if not isinstance(row, dict):
            issues.append("INVALID_VECTOR_INDEX_ENTRY")
            continue
        name = row.get("IndexName")
        if not isinstance(name, str) or _validate_target(index_name=name) is not None:
            issues.append("INVALID_VECTOR_INDEX_NAME")
            continue
        if name in seen:
            issues.append("DUPLICATE_VECTOR_INDEX_NAME")
            continue
        seen.add(name)
        distance = row.get("DistanceFunction")
        state = row.get("IndexStatus")
        backfilling = row.get("Backfilling")
        schema = row.get("SearchSchema")
        entry = {
            "index_name": name,
            "dimensions": row.get("Dimensions"),
            "distance_function": (distance if isinstance(distance, str)
                                  and distance in _VECTOR_DISTANCE_FUNCTIONS else None),
            "index_status": state if isinstance(state, str) and state in _VECTOR_INDEX_STATES else None,
            # Backfilling=True 동안 SearchVectors 결과가 불완전할 수 있다(공식 문서).
            "backfilling": backfilling if type(backfilling) is bool else None,
            "search_schema_attribute_count": (len(schema) if isinstance(schema, list)
                                              and len(schema) <= 100 else None),
            "projection_metadata": _projection_metadata(row.get("Projection")),
            "item_count": row.get("ItemCount"),
            "size_bytes": row.get("IndexSizeBytes"),
            "status": "ok",
        }
        _metadata_numbers(entry, ("dimensions", "item_count", "size_bytes"))
        if entry["dimensions"] is not None and entry["dimensions"] < 1:
            entry["dimensions"] = None
            entry["status"] = "partial"
        missing = [key for key in ("dimensions", "distance_function", "index_status") if entry[key] is None]
        if missing:
            entry["status"] = "partial"
            entry["issues"] = sorted(set(entry.get("issues", []) + ["MISSING_VECTOR_FIELD:" + k for k in missing]))
        out["indexes"].append(entry)
    out["index_count"] = len(out["indexes"])
    out["status"] = ("partial" if issues or any(i["status"] != "ok" for i in out["indexes"])
                     else "ok" if out["indexes"] else "not_configured")
    out["complete"] = out["status"] in ("ok", "not_configured") and not issues
    out["issues"] = sorted(set(issues))
    # 누락·중복 행이 하나라도 있으면 열거가 전수가 아니므로 차원 축이 고정됐다고 보지 않는다.
    out["dimension_axis_determined"] = (bool(out["indexes"]) and not issues
                                        and all(i["dimensions"] is not None for i in out["indexes"]))
    return out


def _index_entry(index, kind):
    """DescribeTable 응답의 GSI/LSI 항목에서 추가 호출 없이 얻는 용량/크기/상태를 정리한다."""
    if not isinstance(index, dict):
        return {"status": "error", "issues": ["INVALID_INDEX_METADATA"]}
    for key in ("ProvisionedThroughput", "OnDemandThroughput", "Projection"):
        if index.get(key) is not None and not isinstance(index[key], dict):
            return {"status": "error", "issues": ["INVALID_INDEX_METADATA"]}
    throughput = index.get("ProvisionedThroughput") or {}
    on_demand = index.get("OnDemandThroughput") or {}
    projection = _projection_metadata(index.get("Projection"))
    entry = {
        "index_name": index.get("IndexName"),
        "index_type": kind,
        "item_count": index.get("ItemCount"),
        "size_bytes": index.get("IndexSizeBytes"),
        "size_mb": None,
        "projection_type": projection["projection_type"],
        "projection_metadata": projection,
    }
    if kind == "GSI":
        entry["index_status"] = index.get("IndexStatus")
        entry["warm_throughput"] = _warm_throughput(index.get("WarmThroughput"), "GSI")
        # Backfilling=True 는 GSI 백필이 진행 중임을 알려주는 권위 신호다
        # (OnlineIndexPercentageProgress 지표가 결측일 때도 진행 여부를 알 수 있다).
        entry["backfilling"] = index.get("Backfilling")
        entry["read_capacity"] = throughput.get("ReadCapacityUnits")
        entry["write_capacity"] = throughput.get("WriteCapacityUnits")
        if on_demand:
            entry["on_demand_max_read_request_units"] = on_demand.get("MaxReadRequestUnits")
            entry["on_demand_max_write_request_units"] = on_demand.get("MaxWriteRequestUnits")
    _metadata_numbers(entry, ("item_count", "size_bytes", "read_capacity", "write_capacity"))
    _metadata_numbers(entry, ("on_demand_max_read_request_units", "on_demand_max_write_request_units"), allow_unlimited=True)
    entry["size_mb"] = round(entry["size_bytes"] / 1048576, 2) if entry.get("size_bytes") is not None else None
    return entry


def _authoritative_read(fn, table_name, **kwargs):
    """권위 응답 조회를 호출자로 예외가 새지 않게 감싼다.

    클라이언트 생성 단계(리전/자격증명/감사훅)에서 나는 예외는 각 helper 의 try 밖에서
    발생하므로, 감싸지 않으면 '권위 근거 미확인 → unknown 보존' 계약이 예외로 깨진다.
    """
    try:
        result = fn(table_name, **kwargs)
    except Exception as exc:
        return {"status": "error", "describe_table_status": "error",
                "error": type(exc).__name__, "error_code": _aws_error_code(exc),
                "note": "권위 응답 조회가 실패했다 — 미구성으로 단정하지 않는다."}
    if not isinstance(result, dict):
        return {"status": "error", "describe_table_status": "error",
                "error": "INVALID_RESULT", "error_code": None}
    return result

def _describe_table_context(table_name, include_ttl=True, ddb=None):
    """DescribeTable(+선택 DescribeTimeToLive)로 권위 있는 구성 컨텍스트를 읽는다(읽기 전용).

    CloudWatch 지표만으로는 과금 모드·GSI 백필 여부·TTL 활성 여부를 알 수 없어
    (1) 온디맨드 테이블에 Provisioned 조치를 권고하거나 (2) TTL 미설정으로 당연히 결측인 값을
    '삭제 없음' 으로 오진하는 사고가 난다. item_count/size_bytes 는 약 6시간 주기 근사치다.
    """
    invalid = _validate_target(table_name=table_name)
    if invalid:
        return invalid
    client = ddb or _get_ddb_client()
    try:
        desc = client.describe_table(TableName=table_name)["Table"]
        if not isinstance(desc, dict) or desc.get("TableName") != table_name:
            raise ValueError("INVALID_TABLE_RESPONSE")
        for key in ("GlobalSecondaryIndexes", "LocalSecondaryIndexes", "Replicas", "VectorIndexes"):
            rows = desc.get(key, [])
            if not isinstance(rows, list) or len(rows) > 200 or any(not isinstance(row, dict) for row in rows):
                raise ValueError("INVALID_TABLE_CHILDREN")
        for key in ("ProvisionedThroughput", "OnDemandThroughput", "StreamSpecification", "BillingModeSummary", "TableClassSummary"):
            if desc.get(key) is not None and not isinstance(desc[key], dict):
                raise ValueError("INVALID_TABLE_METADATA")
    except Exception as exc:
        return {"status": "error", "table_name": table_name,
                "error": type(exc).__name__, "error_code": _aws_error_code(exc),
                "note": ("DescribeTable 실패 — 과금 모드/GSI/TTL 컨텍스트 미확인이다. 권한 거부와 "
                         "미존재 테이블은 error_code 로 구분한다(값 0 이 아님)."),
                **_permission_state(exc, ("dynamodb:DescribeTable",))}
    gsis = desc.get("GlobalSecondaryIndexes") or []
    lsis = desc.get("LocalSecondaryIndexes") or []
    throughput = desc.get("ProvisionedThroughput") or {}
    on_demand = desc.get("OnDemandThroughput") or {}
    stream_spec = desc.get("StreamSpecification") or {}
    replicas = _replica_metadata(desc.get("Replicas"))
    context = {
        "status": "ok",
        "table_name": table_name,
        "describe_table_status": "ok",
        "table_status": desc.get("TableStatus"),
        "warm_throughput": _warm_throughput(desc.get("WarmThroughput")),
        "item_count": desc.get("ItemCount"),
        "size_bytes": desc.get("TableSizeBytes"),
        "size_mb": None,
        "billing_mode": (desc.get("BillingModeSummary") or {}).get("BillingMode"),
        "billing_mode_source": ("BillingModeSummary" if (desc.get("BillingModeSummary") or {}).get("BillingMode")
                                else "absent"),
        "table_class": (desc.get("TableClassSummary") or {}).get("TableClass"),
        "read_capacity": throughput.get("ReadCapacityUnits"),
        "write_capacity": throughput.get("WriteCapacityUnits"),
        "deletion_protection_enabled": desc.get("DeletionProtectionEnabled"),
        "gsi_count": len(gsis),
        "lsi_count": len(lsis),
        "global_secondary_indexes": [_index_entry(i, "GSI") for i in gsis],
        "local_secondary_indexes": [_index_entry(i, "LSI") for i in lsis],
        "replica_regions": [r["region_name"] for r in replicas["replicas"]],
        "replica_metadata": replicas,
        "vector_index_metadata": _vector_index_metadata(desc.get("VectorIndexes")),
        "stream_enabled": stream_spec.get("StreamEnabled"),
        "stream_view_type": stream_spec.get("StreamViewType"),
        "latest_stream_label": desc.get("LatestStreamLabel"),
        "approximate_metadata": True,
        "metadata_note": ("item_count/size_bytes(테이블·인덱스 공통)는 AWS 내부 약 6시간 주기로 갱신되는 "
                          "근사치이며 CloudWatch 시계열이 아니다. Scan 은 호출하지 않는다."),
    }
    if on_demand:
        context["on_demand_max_read_request_units"] = on_demand.get("MaxReadRequestUnits")
        context["on_demand_max_write_request_units"] = on_demand.get("MaxWriteRequestUnits")
    _metadata_numbers(context, ("item_count", "size_bytes", "read_capacity", "write_capacity"))
    _metadata_numbers(context, ("on_demand_max_read_request_units", "on_demand_max_write_request_units"), allow_unlimited=True)
    context["size_mb"] = round(context["size_bytes"] / 1048576, 2) if context.get("size_bytes") is not None else None
    if context["billing_mode"] is None:
        # BillingModeSummary 는 PROVISIONED 테이블에서 생략될 수 있다 — 추정 사실을 분리해 남긴다.
        context["billing_mode_inferred"] = ("PROVISIONED" if (context.get("read_capacity") or 0) > 0
                                            else None)
    mode = context.get("billing_mode")
    if mode is not None and mode not in ("PAY_PER_REQUEST", "PROVISIONED"):
        context["billing_mode"] = None
        context["billing_mode_source"] = "invalid"
    context["billing_mode_status"] = ("ok" if context.get("billing_mode") in ("PAY_PER_REQUEST", "PROVISIONED")
        or context.get("billing_mode_inferred") == "PROVISIONED" else "unknown")
    names = [entry.get("IndexName") for entry in gsis]
    names_valid = all(isinstance(name, str) and _validate_target(index_name=name) is None for name in names)
    context["gsi_inventory_status"] = "ok" if names_valid and len(set(names)) == len(names) else "unknown"
    context["encryption_evidence"] = encryption_context(desc, table_name)
    if include_ttl:
        context["time_to_live"] = _describe_ttl(table_name, client)
    context["status"] = _summary_status(context)
    return context


def _describe_ttl(table_name, ddb=None):
    """DescribeTimeToLive: TTL 활성 여부/속성명. TTL 미설정이면 삭제 지표 결측이 정상이라는 근거다."""
    client = ddb or _get_ddb_client()
    try:
        ttl = client.describe_time_to_live(TableName=table_name).get("TimeToLiveDescription", {})
        if not isinstance(ttl, dict):
            raise ValueError("INVALID_TTL_RESPONSE")
    except Exception as exc:
        return {"status": "error", "error": type(exc).__name__,
                "error_code": _aws_error_code(exc),
                "note": "DescribeTimeToLive 실패 — TTL 활성 여부 미확인(비활성으로 단정하지 않는다).",
                **_permission_state(exc, ("dynamodb:DescribeTimeToLive",))}
    state = ttl.get("TimeToLiveStatus")
    known = isinstance(state, str) and state in {"ENABLED", "ENABLING", "DISABLED", "DISABLING"}
    attribute = ttl.get("AttributeName")
    attribute_valid = attribute is None or (isinstance(attribute, str) and 1 <= len(attribute) <= 255)
    return {"status": "ok" if known and attribute_valid else "unknown",
            "ttl_status": state if known else None,
            "attribute_name": attribute if attribute_valid else None}


# DescribeLimits 는 공식 문서상 분당 1회 초과 호출 시 스로틀된다. 스로틀/권한 거부/한도 부재를
# 서로 다른 사실로 보고하기 위한 코드 집합과 재시도 간격(초).
_LIMITS_THROTTLE_CODES = ("ThrottlingException", "Throttling", "ThrottledException",
                          "LimitExceededException", "TooManyRequestsException",
                          "RequestLimitExceeded", "ProvisionedThroughputExceededException")
# DescribeLimits per-minute constraint, AWS API Reference (DescribeLimits):
#   "DescribeLimits should only be called periodically. You can expect throttling
#    errors if you call it more than once in a minute."
#   https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_DescribeLimits.html
# The interval below is that fixed documented value, not a Retry-After header read
# from the response; DynamoDB returns no retry hint for this API.
_LIMITS_MIN_CALL_INTERVAL_SECONDS = 60


def _describe_account_limits(ddb=None):
    """DescribeLimits: 계정/테이블 단위 프로비저닝 용량 상한(공식 API).

    CloudWatch AccountMax* 지표는 발행을 기다려야 하고 창 안에 데이터포인트가 없으면 결측이지만,
    DescribeLimits 는 현재 한도를 직접 돌려준다. 온디맨드 테이블/GSI 에는 적용되지 않는 한도이며
    공식 문서는 분당 1회 이상 호출 시 스로틀을 경고하므로 온디맨드 진단에서만 호출한다.
    """
    client = ddb or _get_ddb_client()
    try:
        resp = client.describe_limits()
        if not isinstance(resp, dict):
            raise ValueError("INVALID_LIMITS_RESPONSE")
    except Exception as exc:
        code = _aws_error_code(exc)
        out = {"status": "error", "error": type(exc).__name__,
               "error_code": code,
               "limits_known": False,
               "note": ("DescribeLimits 실패 — 계정 한도 미확인(0 이 아님). 권한"
                        "(dynamodb:DescribeLimits) 또는 분당 1회 호출 제한을 확인해야 한다."),
               **_permission_state(exc, ("dynamodb:DescribeLimits",))}
        if code in _LIMITS_THROTTLE_CODES:
            # 스로틀은 '한도 없음' 도 '권한 없음' 도 아니다 — 재시도 가능한 미조회로 공시한다.
            out["throttled"] = True
            out["retry_after_seconds"] = _LIMITS_MIN_CALL_INTERVAL_SECONDS
            out["note"] = ("DescribeLimits 호출 제한(권장 분당 1회)에 걸려 계정 한도를 조회하지 못했다 — "
                           "권한 문제나 한도 부재가 아니며, 미조회 값을 0 이나 '여유 있음' 으로 "
                           "읽어서는 안 된다. %d초 후 재시도한다."
                           % _LIMITS_MIN_CALL_INTERVAL_SECONDS)
        return out
    out = {
        "status": "ok",
        "account_max_read_capacity_units": resp.get("AccountMaxReadCapacityUnits"),
        "account_max_write_capacity_units": resp.get("AccountMaxWriteCapacityUnits"),
        "table_max_read_capacity_units": resp.get("TableMaxReadCapacityUnits"),
        "table_max_write_capacity_units": resp.get("TableMaxWriteCapacityUnits"),
        "scope": "account+region (provisioned 전용)",
        "note": ("프로비저닝 용량 한도다 — 온디맨드 테이블/GSI 에는 적용되지 않는다(공식 문서). "
                 "GSI 용량도 이 한도를 함께 소비한다. 호출 빈도 제한(분당 1회 권장)이 있다."),
    }
    fields = ("account_max_read_capacity_units", "account_max_write_capacity_units", "table_max_read_capacity_units", "table_max_write_capacity_units")
    _metadata_numbers(out, fields)
    if any(out.get(key) is None for key in fields):
        out["status"] = "partial" if any(out.get(key) is not None for key in fields) else "unknown"
    return out


_AAS_SERVICE_NAMESPACE = "dynamodb"
# 공식 모델(application-autoscaling 2016-02-06) ScalableDimension enum 중 DynamoDB 전용 4개만 받는다.
_AAS_DIMENSIONS = {
    "dynamodb:table:ReadCapacityUnits": ("table", "read"),
    "dynamodb:table:WriteCapacityUnits": ("table", "write"),
    "dynamodb:index:ReadCapacityUnits": ("index", "read"),
    "dynamodb:index:WriteCapacityUnits": ("index", "write"),
}
_AAS_EXPECTED_METRIC = {"read": "DynamoDBReadCapacityUtilization",
                        "write": "DynamoDBWriteCapacityUtilization"}
_AAS_POLICY_TYPES = {"StepScaling", "TargetTrackingScaling", "PredictiveScaling"}
_AAS_TARGET_PERMISSION = "application-autoscaling:DescribeScalableTargets"
_AAS_POLICY_PERMISSION = "application-autoscaling:DescribeScalingPolicies"
_AAS_MAX_INDEX_RESOURCES = 10
_AAS_MAX_POLICY_CALLS = 4
# 호출 예산은 '리소스 수'가 아니라 '페이지 수'로 정해진다. DescribeScalableTargets 는 요청한
# 리소스(최대 11개)의 대상을 한 응답에 담는 것이 정상이고, DescribeScalingPolicies 는 리소스당
# 차원 2개가 상한이므로 1페이지로 끝난다. 아래 상한은 그 정상 경로의 여유분이며, 최악의 경우에도
# 호출 수는 _AAS_MAX_API_CALLS 를 넘지 않는다.
_AAS_MAX_TARGET_PAGES = 5
_AAS_MAX_POLICY_PAGES = 2
_AAS_MAX_API_CALLS = _AAS_MAX_TARGET_PAGES + _AAS_MAX_POLICY_CALLS * _AAS_MAX_POLICY_PAGES
_AAS_PERMISSION_NOTE = ("자동 확장 구성은 CloudWatch 에 발행되지 않는다 — 권한이 없으면 "
                        "Min/Max/목표 사용률을 알 수 없고, 결측을 '자동 확장 없음' 으로 "
                        "해석하지 않는다.")


def _get_autoscaling_client():
    return boto3.client("application-autoscaling", region_name=os.getenv("AWS_REGION", "ap-northeast-2"),
                        config=_AWS_CONFIG)


def _aas_resource_id(table_name, index_name=None):
    return "table/%s" % table_name if index_name is None else "table/%s/index/%s" % (table_name, index_name)


def _aas_flag(value):
    """A missing suspension flag is unknown, never False: suspended scale-out changes the advice."""
    return value if type(value) is bool else None


def _aas_pages(method, max_pages, **kwargs):
    """Follow NextToken under an explicit page budget; a repeated or oversized token is refused."""
    seen, token = set(), None
    for number in range(max_pages):
        page = method(**dict(kwargs, NextToken=token)) if token else method(**kwargs)
        if not isinstance(page, dict):
            raise ValueError("INVALID_PAGE")
        yield page
        token = page.get("NextToken")
        if not token:
            return
        if not isinstance(token, str) or len(token) > 8192 or token in seen:
            raise ValueError("REPEATED_OR_INVALID_PAGE_TOKEN")
        seen.add(token)
    raise ValueError("PAGE_CAP")


def _aas_scope(raw, allowed):
    """Accept only this table's own DynamoDB resources; another table's config is never attributed."""
    dimension, resource = raw.get("ScalableDimension"), raw.get("ResourceId")
    if dimension not in _AAS_DIMENSIONS:
        return None, "UNSUPPORTED_SCALABLE_DIMENSION"
    if raw.get("ServiceNamespace") != _AAS_SERVICE_NAMESPACE or resource not in allowed:
        return None, "FOREIGN_RESOURCE_IGNORED"
    scope, direction = _AAS_DIMENSIONS[dimension]
    index_name = resource.split("/index/")[1] if "/index/" in resource else None
    if (index_name is not None) != (scope == "index"):
        return None, "RESOURCE_DIMENSION_KIND_MISMATCH"
    return {"resource_id": resource, "scalable_dimension": dimension, "scope": scope,
            "direction": direction, "index_name": index_name}, None


def _aas_target(raw, allowed):
    if not isinstance(raw, dict):
        return None, "INVALID_SCALABLE_TARGET"
    entry, issue = _aas_scope(raw, allowed)
    if entry is None:
        return None, issue
    suspended = raw.get("SuspendedState")
    suspended = suspended if isinstance(suspended, dict) else {}
    entry.update(status="ok", min_capacity=raw.get("MinCapacity"), max_capacity=raw.get("MaxCapacity"),
                 suspended={"dynamic_scaling_in": _aas_flag(suspended.get("DynamicScalingInSuspended")),
                            "dynamic_scaling_out": _aas_flag(suspended.get("DynamicScalingOutSuspended")),
                            "scheduled_scaling": _aas_flag(suspended.get("ScheduledScalingSuspended"))})
    _metadata_numbers(entry, ("min_capacity", "max_capacity"))
    if entry["min_capacity"] is None or entry["max_capacity"] is None:
        entry["status"] = "partial"
        entry["issues"] = sorted(set(entry.get("issues", []) + ["MISSING_CAPACITY_BOUND"]))
    elif entry["min_capacity"] > entry["max_capacity"]:
        entry["status"] = "partial"
        entry["issues"] = sorted(set(entry.get("issues", []) + ["MIN_EXCEEDS_MAX"]))
    entry["capacity_pinned"] = (None if entry["min_capacity"] is None or entry["max_capacity"] is None
                                else entry["min_capacity"] == entry["max_capacity"])
    return entry, None


def _aas_policy(raw, allowed):
    if not isinstance(raw, dict):
        return None, "INVALID_SCALING_POLICY"
    entry, issue = _aas_scope(raw, allowed)
    if entry is None:
        return None, issue
    name = raw.get("PolicyName")
    policy_type = raw.get("PolicyType")
    config = raw.get("TargetTrackingScalingPolicyConfiguration")
    config = config if isinstance(config, dict) else {}
    predefined = config.get("PredefinedMetricSpecification")
    predefined = predefined if isinstance(predefined, dict) else {}
    metric = predefined.get("PredefinedMetricType")
    alarms = raw.get("Alarms")
    entry.update(status="ok",
                 policy_name=name if isinstance(name, str) and len(name) <= 256 else None,
                 policy_type=policy_type if policy_type in _AAS_POLICY_TYPES else None,
                 target_value=finite(config.get("TargetValue")) if config.get("TargetValue") is not None else None,
                 scale_in_cooldown_seconds=config.get("ScaleInCooldown"),
                 scale_out_cooldown_seconds=config.get("ScaleOutCooldown"),
                 disable_scale_in=_aas_flag(config.get("DisableScaleIn")),
                 predefined_metric_type=metric if isinstance(metric, str) and len(metric) <= 128 else None,
                 customized_metric_used=bool(config.get("CustomizedMetricSpecification")),
                 alarm_count=len(alarms) if isinstance(alarms, list) else None)
    _metadata_numbers(entry, ("scale_in_cooldown_seconds", "scale_out_cooldown_seconds"))
    expected = _AAS_EXPECTED_METRIC[entry["direction"]]
    entry["metric_matches_dimension"] = None if entry["predefined_metric_type"] is None else (
        entry["predefined_metric_type"] == expected)
    issues = []
    if entry["policy_type"] is None:
        issues.append("UNKNOWN_POLICY_TYPE")
    if entry["policy_type"] == "TargetTrackingScaling" and entry["target_value"] is None:
        # 목표 사용률 없이는 '현재 사용률이 목표 대비 높다' 를 말할 수 없다.
        issues.append("MISSING_TARGET_VALUE")
    if entry["metric_matches_dimension"] is False:
        issues.append("METRIC_TYPE_DIMENSION_MISMATCH")
    if issues:
        entry["status"] = "partial"
        entry["issues"] = sorted(set(entry.get("issues", []) + issues))
    return entry, None


def _aas_rollup(targets, policies):
    """Join target bounds and the tracking policy per scalable dimension, nothing invented."""
    out = {}
    for target in targets:
        out[target["scalable_dimension"]] = {
            "resource_id": target["resource_id"], "index_name": target["index_name"],
            "min_capacity": target["min_capacity"], "max_capacity": target["max_capacity"],
            "capacity_pinned": target["capacity_pinned"], "suspended": target["suspended"],
            "target_value": None, "policy_name": None, "policy_type": None,
            "disable_scale_in": None, "policy_present": False}
    for policy in policies:
        entry = out.get(policy["scalable_dimension"])
        if entry is None or entry["resource_id"] != policy["resource_id"]:
            continue
        entry["policy_present"] = True
        entry["policy_name"] = policy["policy_name"]
        entry["policy_type"] = policy["policy_type"]
        if policy["policy_type"] == "TargetTrackingScaling":
            entry["target_value"] = policy["target_value"]
            entry["disable_scale_in"] = policy["disable_scale_in"]
    for entry in out.values():
        entry["headroom_decidable"] = bool(entry["policy_present"]) and entry["target_value"] is not None \
            and entry["min_capacity"] is not None and entry["max_capacity"] is not None
    return out


def _describe_autoscaling_config(table_name, index_names=(), aas=None, billing_mode=None):
    """Read this table's Application Auto Scaling configuration with two read-only API families.

    DescribeScalableTargets/DescribeScalingPolicies are the only published source of the
    configured Min/Max capacity and the target utilisation: CloudWatch publishes the consumed
    and provisioned values but never the bounds, so a capacity recommendation is otherwise a
    guess. Nothing is registered, put or modified, and a denial is reported as unavailable with
    the exact action an operator would have to grant - this collector never widens a policy.
    """
    names = [name for name in (index_names or []) if isinstance(name, str) and _NAME_PATTERN.fullmatch(name)]
    truncated = len(names) > _AAS_MAX_INDEX_RESOURCES
    names = names[:_AAS_MAX_INDEX_RESOURCES]
    resources = [_aas_resource_id(table_name)] + [_aas_resource_id(table_name, name) for name in names]
    out = {"status": "ok", "resources_requested": resources, "index_resources_truncated": truncated,
           "api_calls": {"describe_scalable_targets": 0, "describe_scaling_policies": 0,
                         "call_budget_max": _AAS_MAX_API_CALLS,
                         "budget_basis": ("DescribeScalableTargets 최대 %d페이지 + 대상 보유 리소스 최대 %d개 "
                                          "x 리소스당 최대 %d페이지. 정상 경로는 1 + 리소스수(최대 %d) 회다."
                                          % (_AAS_MAX_TARGET_PAGES, _AAS_MAX_POLICY_CALLS,
                                             _AAS_MAX_POLICY_PAGES, _AAS_MAX_POLICY_CALLS))},
           "scalable_targets": [], "scaling_policies": [], "issues": [],
           "observation": _point_in_time(),
           "source": "application-autoscaling DescribeScalableTargets/DescribeScalingPolicies (읽기 전용)"}
    if billing_mode == "PAY_PER_REQUEST":
        # 온디맨드 테이블에는 프로비저닝 자동 확장 대상이 없다 — 호출 없이 '해당 없음' 으로 끝낸다.
        return dict(out, status="not_applicable", autoscaling_state="not_applicable",
                    by_dimension={}, note=("과금 모드가 PAY_PER_REQUEST 라 자동 확장 대상이 존재하지 않는다 "
                                           "— 호출하지 않았다(결측 아님)."))
    client = aas or _get_autoscaling_client()
    rows = []
    try:
        for page in _aas_pages(client.describe_scalable_targets, _AAS_MAX_TARGET_PAGES,
                               ServiceNamespace=_AAS_SERVICE_NAMESPACE, ResourceIds=resources):
            out["api_calls"]["describe_scalable_targets"] += 1
            page_rows = page.get("ScalableTargets")
            if not isinstance(page_rows, list):
                raise ValueError("INVALID_SCALABLE_TARGETS_PAGE")
            rows.extend(page_rows)
    except Exception as exc:
        if not rows:
            return dict(out, status="unavailable", autoscaling_state="unknown", by_dimension={},
                        error=type(exc).__name__, error_code=_aws_error_code(exc),
                        issues=sorted(set(out["issues"] + ["DESCRIBE_SCALABLE_TARGETS_FAILED"])),
                        note=_AAS_PERMISSION_NOTE,
                        **_permission_state(exc, (_AAS_TARGET_PERMISSION,)))
        out["issues"].append("SCALABLE_TARGETS_PARTIAL:" + type(exc).__name__)
    allowed = set(resources)
    for raw in rows:
        entry, issue = _aas_target(raw, allowed)
        if entry is None:
            out["issues"].append(issue)
            continue
        out["scalable_targets"].append(entry)
    policy_resources = []
    for entry in out["scalable_targets"]:
        if entry["resource_id"] not in policy_resources:
            policy_resources.append(entry["resource_id"])
    out["policy_calls_truncated"] = len(policy_resources) > _AAS_MAX_POLICY_CALLS
    policy_rows = []
    for resource in policy_resources[:_AAS_MAX_POLICY_CALLS]:
        try:
            for page in _aas_pages(client.describe_scaling_policies, _AAS_MAX_POLICY_PAGES,
                                   ServiceNamespace=_AAS_SERVICE_NAMESPACE, ResourceId=resource):
                out["api_calls"]["describe_scaling_policies"] += 1
                page_rows = page.get("ScalingPolicies")
                if not isinstance(page_rows, list):
                    raise ValueError("INVALID_SCALING_POLICIES_PAGE")
                policy_rows.extend(page_rows)
        except Exception as exc:
            out["policies_unavailable"] = dict(
                {"resource_id": resource, "error": type(exc).__name__,
                 "error_code": _aws_error_code(exc), "note": _AAS_PERMISSION_NOTE},
                **_permission_state(exc, (_AAS_POLICY_PERMISSION,)))
            out["issues"].append("DESCRIBE_SCALING_POLICIES_FAILED")
            break
    for raw in policy_rows:
        entry, issue = _aas_policy(raw, allowed)
        if entry is None:
            out["issues"].append(issue)
            continue
        out["scaling_policies"].append(entry)
    out["by_dimension"] = _aas_rollup(out["scalable_targets"], out["scaling_policies"])
    out["autoscaling_state"] = "configured" if out["scalable_targets"] else "not_configured"
    if out["scalable_targets"]:
        note = ("자동 확장 대상 %d건을 확인했다. Min/Max 와 목표 사용률은 조치 가능 범위의 경계이며, "
                "값이 없는 항목(headroom_decidable=false)은 증설 권고 근거로 쓸 수 없다."
                % len(out["scalable_targets"]))
    else:
        note = ("요청한 리소스에 등록된 자동 확장 대상이 없다(호출 성공). 프로비저닝 용량이 고정이라는 뜻이며, "
                "권한 부족으로 모르는 상태와 구분된다.")
    if truncated:
        note += " 인덱스 리소스가 상한 %d개로 잘렸다 — 전수가 아니다." % _AAS_MAX_INDEX_RESOURCES
    if out.get("policy_calls_truncated"):
        note += " 정책 조회가 상한 %d콜로 잘렸다 — 정책 없음이 아니다." % _AAS_MAX_POLICY_CALLS
    out["note"] = note
    out["issues"] = sorted(set(out["issues"]))
    degraded = out["issues"] or truncated or out.get("policy_calls_truncated") \
        or any(entry.get("status") != "ok" for entry in out["scalable_targets"] + out["scaling_policies"])
    out["status"] = "partial" if degraded else "ok"
    return out


# 공식 모델(dynamodb 2012-08-10) DestinationStatus enum. 목록 밖 값은 해석하지 않는다.
_KDS_STATUSES = {"ENABLING", "ACTIVE", "DISABLING", "DISABLED", "ENABLE_FAILED", "UPDATING"}
_KDS_PRECISIONS = {"MILLISECOND", "MICROSECOND"}
_KDS_STREAM_ARN = re.compile(r"^arn:aws(?:-[a-z0-9-]+)?:kinesis:[a-z0-9-]+:[0-9]{12}:stream/[A-Za-z0-9_.-]{1,128}$")
_KDS_PERMISSION = "dynamodb:DescribeKinesisStreamingDestination"
_KDS_MAX_DESTINATIONS = 5
_KDS_MAX_DESCRIPTION = 256


def _kds_destination(raw):
    """Keep only the official fields; an unknown status is reported as unknown, not as DISABLED."""
    if not isinstance(raw, dict):
        return None
    status = raw.get("DestinationStatus")
    precision = raw.get("ApproximateCreationDateTimePrecision")
    arn = raw.get("StreamArn")
    description = raw.get("DestinationStatusDescription")
    entry = {
        "stream_arn": arn if isinstance(arn, str) and _KDS_STREAM_ARN.fullmatch(arn) else None,
        "destination_status": status if status in _KDS_STATUSES else None,
        "approximate_creation_date_time_precision": precision if precision in _KDS_PRECISIONS else None,
        "destination_status_description": (description[:_KDS_MAX_DESCRIPTION]
                                           if isinstance(description, str) else None),
        "status": "ok",
    }
    issues = []
    if entry["stream_arn"] is None:
        issues.append("INVALID_STREAM_ARN")
    if entry["destination_status"] is None:
        issues.append("UNKNOWN_DESTINATION_STATUS")
    if issues:
        entry["status"] = "partial"
        entry["issues"] = sorted(issues)
    return entry


def _describe_kinesis_destination(table_name, ddb=None):
    """Read the table's Kinesis Data Streams destination state with one read-only call.

    This is the only authoritative source of DestinationStatus: CloudWatch publishes
    AgeOfOldestRecord/ThrottledPutRecordCount for the stream but never says whether the
    destination is ACTIVE, ENABLE_FAILED or absent, so a CDC gap cannot otherwise be told
    apart from a destination that was never enabled. Nothing is enabled or disabled here.
    """
    client = ddb or _get_ddb_client()
    out = {"status": "ok", "destinations": [], "destination_count": 0,
           "observation": _point_in_time(),
           "source": "dynamodb DescribeKinesisStreamingDestination (읽기 전용 1회)"}
    try:
        resp = client.describe_kinesis_streaming_destination(TableName=table_name)
    except Exception as exc:
        return dict(out, status="unavailable", kinesis_destination_state="unknown",
                    error=type(exc).__name__, error_code=_aws_error_code(exc),
                    note=("Kinesis 연동 상태는 CloudWatch 에 발행되지 않는다 — 미수집을 "
                          "'연동 없음' 으로 해석하지 않는다."),
                    **_permission_state(exc, (_KDS_PERMISSION,)))
    if not isinstance(resp, dict):
        return dict(out, status="unavailable", kinesis_destination_state="unknown",
                    error="INVALID_RESPONSE", error_code=None,
                    note="응답 형식이 공식 모델과 달라 해석하지 않았다.",
                    collection_state="unavailable_call_failed",
                    required_permission=[_KDS_PERMISSION], action_blocked=True,
                    permission_note="호출이 실패했다 — 권한 거부로 단정하지 않고 미수집으로 보고한다.")
    issues = []
    echoed = resp.get("TableName")
    if isinstance(echoed, str) and echoed not in (table_name, ) and not echoed.endswith("/" + table_name):
        # 다른 테이블의 연동 상태를 이 테이블에 귀속하지 않는다.
        return dict(out, status="unavailable", kinesis_destination_state="unknown",
                    error="TABLE_NAME_MISMATCH", error_code=None,
                    note="응답이 다른 테이블을 가리켜 귀속하지 않았다.", issues=["TABLE_NAME_MISMATCH"])
    rows = resp.get("KinesisDataStreamDestinations")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        issues.append("INVALID_DESTINATION_LIST")
        rows = []
    if len(rows) > _KDS_MAX_DESTINATIONS:
        issues.append("DESTINATION_LIST_TRUNCATED")
    for raw in rows[:_KDS_MAX_DESTINATIONS]:
        entry = _kds_destination(raw)
        if entry is None:
            issues.append("INVALID_DESTINATION_ENTRY")
            continue
        out["destinations"].append(entry)
    out["destination_count"] = len(out["destinations"])
    statuses = [e["destination_status"] for e in out["destinations"]]
    if not out["destinations"]:
        out["kinesis_destination_state"] = "none_configured"
        out["note"] = ("이 테이블에 Kinesis 연동이 등록되어 있지 않다(호출 성공). 권한 부족으로 "
                       "모르는 상태와 구분된다.")
    elif "ACTIVE" in statuses:
        out["kinesis_destination_state"] = "active"
        out["note"] = ("연동이 ACTIVE 다. CDC 지연 판단은 Kinesis 측 지표(별도 소유)와 함께 봐야 하며 "
                       "이 호출만으로 지연 여부는 알 수 없다.")
    elif any(status in ("ENABLING", "DISABLING", "UPDATING") for status in statuses):
        out["kinesis_destination_state"] = "transitioning"
        out["note"] = "연동이 전환 중이다 — 이 구간의 결측을 장애로 단정하지 않는다."
    elif "ENABLE_FAILED" in statuses:
        out["kinesis_destination_state"] = "enable_failed"
        out["note"] = "연동 활성화가 실패한 상태다 — CDC 결측의 직접 원인 후보다."
    elif any(status is None for status in statuses):
        # 공식 enum 밖의 DestinationStatus 를 DISABLED 로 해석하면 결측이 정상이라고 오판한다.
        out["kinesis_destination_state"] = "unknown"
        out["note"] = ("응답의 DestinationStatus 가 공식 enum 밖이라 상태를 단정하지 않았다 — "
                       "DISABLED(결측 정상)로 해석하지 않는다.")
    else:
        out["kinesis_destination_state"] = "disabled"
        out["note"] = "연동이 DISABLED 다 — 스트림 지표 결측이 정상이다."
    if issues or any(e["status"] != "ok" for e in out["destinations"]):
        out["status"] = "partial"
        out["issues"] = sorted(set(issues))
    return out


def _get_cw_client():
    return boto3.client("cloudwatch", region_name=os.getenv("AWS_REGION", "ap-northeast-2"), config=_AWS_CONFIG)


def _get_ddb_client():
    return boto3.client("dynamodb", region_name=os.getenv("AWS_REGION", "ap-northeast-2"), config=_AWS_CONFIG)


def _period_for(metric_name):
    return 60 if metric_name in _ONE_MINUTE_METRICS else 300


def _window(period_minutes):
    end = datetime.now(timezone.utc)
    return end - timedelta(minutes=period_minutes), end


class _BoundedList(list):
    def __init__(self):
        super().__init__()
        self.issues = []
        self.pages = 0


def _bounded_pages(iterator):
    # Ten API pages even if no matching metric rows exist.
    seen = set()
    for number, page in enumerate(islice(iterator, _MAX_PAGES)):
        if not isinstance(page, dict):
            raise ValueError('INVALID_PAGE')
        yield page
        token = page.get('NextToken') or page.get('LastEvaluatedTableName')
        if token:
            if not isinstance(token, str) or len(token) > 8192 or token in seen:
                raise ValueError('REPEATED_OR_INVALID_PAGE_TOKEN')
            seen.add(token)
        if number == _MAX_PAGES - 1 and token:
            raise ValueError('PAGE_CAP')


def _list_dimension_combos(cw, metric_name, dimension_filter, required_names):
    combos = _BoundedList()
    required = set(required_names) if required_names is not None else None
    wanted = {d['Name']: d.get('Value') for d in dimension_filter}
    seen = set()
    try:
        pages = cw.get_paginator('list_metrics').paginate(
            Namespace=NAMESPACE, MetricName=metric_name, Dimensions=dimension_filter)
        for page in _bounded_pages(pages):
            combos.pages += 1
            metrics = page.get('Metrics', [])
            if not isinstance(metrics, list):
                raise ValueError('INVALID_METRIC_LIST')
            if len(metrics) > _MAX_ROWS_PER_PAGE:
                combos.issues.append('PAGE_ROW_CAP')
            for metric in metrics[:_MAX_ROWS_PER_PAGE]:
                if not isinstance(metric, dict):
                    combos.issues.append('INVALID_METRIC'); continue
                dims = metric.get('Dimensions', [])
                if not isinstance(dims, list) or any(not isinstance(d, dict) for d in dims):
                    combos.issues.append('INVALID_DIMENSIONS'); continue
                if len(dims) > 30 or any(not isinstance(d.get('Name'), str) or not isinstance(d.get('Value'), str)
                                          or not d['Value'] or len(d['Value']) > 1024 for d in dims):
                    combos.issues.append('INVALID_DIMENSIONS'); continue
                names = [d['Name'] for d in dims]
                if len(names) != len(set(names)):
                    combos.issues.append('DUPLICATE_DIMENSION_NAME'); continue
                if required is not None and set(names) != required:
                    continue
                actual = {d['Name']: d['Value'] for d in dims}
                if any(actual.get(k) != v for k, v in wanted.items() if v is not None):
                    combos.issues.append('TARGET_DIMENSION_MISMATCH'); continue
                if metric.get('Namespace', NAMESPACE) != NAMESPACE or metric.get('MetricName', metric_name) != metric_name:
                    combos.issues.append('METRIC_IDENTITY_MISMATCH'); continue
                signature = tuple(sorted(actual.items()))
                if signature in seen:
                    continue
                seen.add(signature)
                if len(combos) >= _MAX_DIMENSION_COMBOS:
                    combos.issues.append('DIMENSION_CAP'); return combos
                combos.append([{'Name': k, 'Value': v} for k, v in signature])
    except Exception as exc:
        if not combos:
            raise
        combos.issues.append('DISCOVERY_INCOMPLETE:' + type(exc).__name__)
    return combos


def _aggregate(stat, values):
    if not values:
        return None
    if stat not in {"Sum", "SampleCount", "Maximum", "Minimum", "Average", "p99"}:
        raise ValueError("UNSUPPORTED_STATISTIC")
    if stat == "Sum":
        return sum(values)
    if stat in ("Maximum", "p99"):
        return max(values)
    if stat == "Minimum":
        return min(values)
    if stat == "SampleCount":
        return sum(values)
    return sum(values) / len(values)


def _fetch(cw, queries, start, end, call_meta=None):
    """Aggregate only validated, distinct in-window points, preserving incompleteness."""
    index, payload, state = {}, [], {}
    # 실제 SDK 호출 시도 수(실패 포함). 계정 단위 누적 예산이 아니라 이 호출 1회의 사용량이다.
    calls = {"get_metric_data_attempts": 0, "chunks": 0, "pages": 0}
    for i, query in enumerate(queries):
        key, name, dims, stat = query[:4]
        if key in state:
            return {q[0]: {'status': 'error', 'value': None, 'issues': ['DUPLICATE_QUERY_KEY']} for q in queries}
        qid = 'q%d' % i
        index[qid] = key
        state[key] = {'points': {}, 'issues': [], 'seen': False, 'fatal': False}
        payload.append({'Id': qid, 'MetricStat': {'Metric': {
            'Namespace': query[4] if len(query) > 4 else NAMESPACE,
            'MetricName': name, 'Dimensions': dims}, 'Period': _period_for(name), 'Stat': stat},
            'ReturnData': True})
    for offset in range(0, len(payload), _MAX_QUERIES_PER_CALL):
        chunk = payload[offset:offset + _MAX_QUERIES_PER_CALL]
        calls["chunks"] += 1
        ids = {q['Id'] for q in chunk}
        token, tokens = None, set()
        def mark(issue):
            for q in chunk:
                state[index[q['Id']]]['issues'].append(issue)
        for page in range(_MAX_PAGES):
            kwargs = {'MetricDataQueries': chunk, 'StartTime': start, 'EndTime': end,
                      'ScanBy': 'TimestampAscending', 'MaxDatapoints': 10000}
            if token:
                kwargs['NextToken'] = token
            calls["get_metric_data_attempts"] += 1
            try:
                resp = cw.get_metric_data(**kwargs)
                if not isinstance(resp, dict) or not isinstance(resp.get('MetricDataResults', []), list):
                    raise ValueError('INVALID_METRIC_PAGE')
                calls["pages"] += 1
            except Exception as exc:
                mark('PAGE_FETCH_FAILED:' + type(exc).__name__)
                for q in chunk:
                    state[index[q['Id']]]['fatal'] = True
                break
            batch = resp.get('MetricDataResults', [])
            if len(batch) > _MAX_QUERIES_PER_CALL:
                mark('RESULT_ROW_CAP')
            if resp.get('Messages'):
                mark('CLOUDWATCH_MESSAGES')
            for item in batch[:_MAX_QUERIES_PER_CALL]:
                if not isinstance(item, dict) or item.get('Id') not in ids:
                    mark('UNKNOWN_RESULT_ID'); continue
                entry = state[index[item['Id']]]
                entry['seen'] = True
                status = item.get('StatusCode')
                if status != 'Complete':
                    entry['issues'].append('SOURCE_STATUS:' + (status if isinstance(status, str) and status in {'PartialData', 'Forbidden', 'InternalError'} else 'UNKNOWN'))
                if status in {'InternalError', 'Forbidden'}:
                    entry['fatal'] = True
                if item.get('Messages'):
                    entry['issues'].append('SOURCE_MESSAGES')
                values, stamps = item.get('Values', []), item.get('Timestamps', [])
                if not isinstance(values, list) or not isinstance(stamps, list):
                    entry['issues'].append('INVALID_POINT_ARRAY'); continue
                if len(values) != len(stamps):
                    entry['issues'].append('TIMESTAMP_VALUE_LENGTH_MISMATCH')
                if max(len(values), len(stamps)) > _MAX_POINTS:
                    entry['issues'].append('POINT_CAP')
                for stamp, value in islice(zip(stamps, values), _MAX_POINTS):
                    if not isinstance(stamp, datetime) or stamp.tzinfo is None:
                        entry['issues'].append('INVALID_TIMESTAMP'); continue
                    if not start <= stamp < end:
                        entry['issues'].append('OUT_OF_WINDOW'); continue
                    value = finite(value)
                    if value is None or value < 0:
                        entry['issues'].append('INVALID_NUMERIC'); continue
                    stamp = stamp.astimezone(timezone.utc).isoformat()
                    if stamp in entry['points']:
                        entry['issues'].append('DUPLICATE_TIMESTAMP'); continue
                    if len(entry['points']) >= _MAX_POINTS:
                        entry['issues'].append('POINT_CAP'); break
                    entry['points'][stamp] = value
            token = resp.get('NextToken')
            if not token:
                break
            if not isinstance(token, str) or len(token) > 8192 or token in tokens:
                mark('REPEATED_OR_INVALID_PAGE_TOKEN'); break
            tokens.add(token)
        else:
            if token:
                mark('PAGE_CAP')
    final = {}
    for query in queries:
        key, name, dims, stat = query[:4]
        entry = state[key]
        if not entry['seen'] and not entry['fatal']:
            entry['issues'].append('RESULT_MISSING')
        values = list(entry['points'].values())
        try:
            value = finite(_aggregate(stat, values))
        except (ValueError, TypeError, OverflowError):
            value = None
        if values and value is None:
            entry['issues'].append('NONFINITE_AGGREGATE')
        issues = sorted(set(entry['issues']))
        status = ('partial' if values else 'error') if issues else ('ok' if values else 'no_data')
        period = _period_for(name)
        covered_seconds, coverage_signature = _coverage(entry["points"], period, end)
        final[key] = {'status': status, 'value': round(value, 4) if value is not None else None,
            'statistic': stat, 'aggregation': 'window_sum' if stat in ('Sum', 'SampleCount') else
                ('window_max' if stat in ('Maximum', 'p99') else ('window_min' if stat == 'Minimum' else 'datapoint_mean')),
            'period_seconds': period, 'datapoints': len(values),
            'covered_seconds': covered_seconds, 'coverage_signature': coverage_signature,
            'first_timestamp': min(entry['points']) if values else None,
            'last_timestamp': max(entry['points']) if values else None, 'issues': issues,
            'complete': not issues, 'window_start_utc': start.isoformat(), 'window_end_utc': end.isoformat(),
            'note': 'Validated period samples only; datapoint_mean is not request-weighted; p99 is max of period p99, not window p99.'}
    if isinstance(call_meta, dict):
        call_meta.update(calls)
        call_meta["metric_queries"] = len(queries)
        call_meta["queries_per_get_metric_data_max"] = _MAX_QUERIES_PER_CALL
        call_meta["pages_per_chunk_max"] = _MAX_PAGES
        call_meta["points_per_series_max"] = _MAX_POINTS
    return final


# GetMetricData 요청에 Unit 을 바인딩하지 않는다(단위 불일치 데이터포인트가 필터되어 ok 가
# no_data 로 바뀌는 부작용을 피한다). 따라서 출력 unit 은 공식 문서 카탈로그의 기대 단위이며
# CloudWatch 응답으로 검증된 값이 아니다 — 기존 unit 키는 그대로 두고 출처만 덧붙인다.
_UNIT_SOURCE = "catalog_expected_not_requested"


def _unit_fields(unit):
    return {"unit": unit, "unit_source": _UNIT_SOURCE, "unit_verified": False}


def _dim_label(dims, name):
    for d in dims:
        if d["Name"] == name:
            return d["Value"]
    return None


@tool
def list_dynamodb_tables(max_tables: int = 50, include_ttl: bool = False) -> dict:
    """현재 리전의 DynamoDB 테이블 목록과 DescribeTable 메타데이터를 조회합니다.

    GSI/LSI 는 개수만이 아니라 인덱스별 item_count/size_bytes/상태/백필 여부까지 반환합니다
    (DescribeTable 응답에 이미 포함된 값이라 추가 호출이 없습니다). item_count / table_size_bytes 는
    약 6시간 주기로 갱신되는 근사치입니다(공식 문서). max_tables 로 조회 상한을 조정할 수 있고
    상한을 넘으면 truncated=True 로 공시합니다. include_ttl=True 면 테이블당 DescribeTimeToLive 를
    1회 더 호출하므로(테이블 수에 비례) 기본은 비활성입니다.
    """
    if (not isinstance(max_tables, int) or isinstance(max_tables, bool)
            or not 1 <= max_tables <= _MAX_TABLES_CAP):
        return {"status": "invalid_argument", "invalid_parameter": "max_tables",
                "expected": "1..%d 정수" % _MAX_TABLES_CAP,
                "value": max_tables if isinstance(max_tables, int) else type(max_tables).__name__}
    if type(include_ttl) is not bool:
        return {"status": "invalid_argument", "invalid_parameter": "include_ttl"}
    ddb = _get_ddb_client()
    table_names, list_issues, truncated = [], [], False
    try:
        paginator = ddb.get_paginator('list_tables')
        for page in _bounded_pages(paginator.paginate()):
            names = page.get('TableNames', [])
            if not isinstance(names, list):
                raise ValueError('INVALID_TABLE_LIST')
            for name in names[:_MAX_ROWS_PER_PAGE]:
                if _validate_target(table_name=name):
                    list_issues.append('INVALID_TABLE_NAME'); continue
                if name not in table_names:
                    table_names.append(name)
                if len(table_names) > max_tables:
                    truncated = True; break
            if len(names) > _MAX_ROWS_PER_PAGE:
                list_issues.append('PAGE_ROW_CAP')
            if truncated:
                break
    except Exception as exc:
        list_issues.append('LIST_FAILED:' + type(exc).__name__)
        if not table_names:
            return dict({'status': 'error', 'issues': list_issues, 'error_code': _aws_error_code(exc),
                         'observation': _point_in_time()},
                        **_permission_state(exc, ("dynamodb:ListTables",)))
    truncated = truncated or bool(list_issues)
    tables, failed = [], 0
    for name in table_names[:max_tables]:
        context = _describe_table_context(name, include_ttl=include_ttl, ddb=ddb)
        if context.get("status") not in {"ok", "partial"}:
            failed += 1
            tables.append({"table_name": name, "status": context.get("status"),
                           "error": context.get("error"), "error_code": context.get("error_code")})
            continue
        entry = dict(context)
        if context.get("status") == "partial":
            failed += 1
        tables.append(entry)
    return {
        "status": "partial" if truncated or failed or (include_ttl and _summary_status(tables) in {"error", "partial"}) else "ok",
        "tables": tables,
        "count": len(tables),
        "describe_failed": failed,
        "total_discovered": len(table_names),
        "discovered_count_is_lower_bound": truncated,
        "list_issues": list_issues,
        "truncated": truncated,
        "cap": max_tables,
        "observation": _point_in_time(),
        "note": ("item_count/size_bytes 는 약 6시간 지연 근사치이며 CloudWatch 시계열이 아니다."
                 + (" 테이블 탐색 또는 조회가 제한됐다(발견한 표본 %d개, 조회 상한 %d개, 최대 %d개 반환). "
                    "전수 목록이 아니다. max_tables 를 올리거나 결과를 전수로 해석하지 않는다."
                    % (len(table_names), max_tables, max_tables) if truncated else "")
                 + (" DescribeTable 실패 %d건은 tables[].error 로 남겼다(값 0 아님)." % failed if failed else "")),
        "ttl_included": bool(include_ttl),
    }


@tool
def get_dynamodb_table_metrics(table_name: str, period_minutes: int = 30,
                               include_table_context: bool = True,
                               include_autoscaling_config: bool = False,
                               include_kinesis_destination: bool = False) -> dict:
    """DynamoDB 테이블의 CloudWatch 지표를 공식 차원 계약대로 조회합니다.

    TableName 단독 차원 지표(용량/스로틀/조건부쓰기/TTL)와 TableName+Operation 지표
    (ThrottledRequests/SystemErrors/ReturnedItemCount/SuccessfulRequestLatency)를 분리합니다.
    UserErrors 는 계정+리전 집계 지표이므로 여기서 조회하지 않습니다
    (get_dynamodb_account_metrics 사용). Streams 의 ReturnedBytes/ReturnedRecordsCount 는
    Operation+StreamLabel+TableName 지표이므로 get_dynamodb_stream_metrics 를 사용합니다.

    include_kinesis_destination=True(기본 꺼짐)면 DescribeKinesisStreamingDestination 을 1회
    호출해 Kinesis 연동 상태(DestinationStatus)를 확인합니다. CloudWatch 는 이 상태를 발행하지
    않으므로, 끄면 '연동 없음' 과 '모름' 을 구분할 수 없습니다. 권한이 없으면 unavailable 과 필요한
    IAM 액션을 보고하며 권한을 넓히지 않습니다.

    include_autoscaling_config=True(기본 꺼짐)면 application-autoscaling
    DescribeScalableTargets/DescribeScalingPolicies 를 읽기 전용으로 호출해 자동 확장 Min/Max·목표
    사용률·일시중지 상태를 확인합니다. 이 구성은 CloudWatch 에 발행되지 않으므로, 끄면 '자동 확장
    없음' 과 '모름' 을 구분할 수 없습니다. 권한이 없으면 unavailable_missing_permission 과 필요한
    IAM 액션을 그대로 보고하며(권한을 넓히지 않음), 의존 권고는 차단 상태로 남습니다.

    include_table_context=True(기본)면 DescribeTable/DescribeTimeToLive 를 각 1회 호출해 과금 모드,
    GSI 목록·백필 상태, TTL 활성 여부를 권위 있게 확인하고 지표 해석과 교차검증합니다. 이 교차검증이
    없으면 Provisioned 지표 결측을 '온디맨드' 로, TTL 미설정으로 당연한 결측을 '삭제 없음' 으로 오진합니다.
    """
    invalid = _validate_target(table_name=table_name) or _validate_window(period_minutes)
    if invalid:
        return dict(invalid, table_name=table_name if isinstance(table_name, str) else None)
    if type(include_table_context) is not bool:
        return {"status": "invalid_argument", "invalid_parameter": "include_table_context"}
    if type(include_autoscaling_config) is not bool:
        return {"status": "invalid_argument", "invalid_parameter": "include_autoscaling_config"}
    if type(include_kinesis_destination) is not bool:
        return {"status": "invalid_argument", "invalid_parameter": "include_kinesis_destination"}
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]

    context = None
    if include_table_context:
        context = _describe_table_context(table_name, include_ttl=True)

    queries = [(name, name, base, stats[0]) for name, (stats, _unit) in _TABLE_METRICS.items()]
    operation_combos = {}
    discovery = {}
    for name, (stats, _unit) in _OPERATION_METRICS.items():
        combos, meta = _discover_combos(cw, name, base, ["TableName", "Operation"])
        operation_combos[name] = combos
        discovery[name] = meta
        for dims in combos:
            op = _dim_label(dims, "Operation")
            for stat in stats:
                queries.append((("op", name, op, stat), name, dims, stat))

    source_combos = {}
    for name, (stats, _unit) in _SOURCE_METRICS.items():
        combos, meta = _discover_combos(cw, name, base, ["TableName", "Source"])
        source_combos[name] = combos
        discovery[name + "_by_source"] = meta
        for dims in combos:
            src = _dim_label(dims, "Source")
            for stat in stats:
                queries.append((("src", name, src, stat), name, dims, stat))

    fetch_calls = {}
    fetched = _fetch(cw, queries, start, end, fetch_calls)

    metrics = {}
    for name, (_stats, unit) in _TABLE_METRICS.items():
        entry = dict(fetched[name])
        entry.update(_unit_fields(unit))
        entry["dimensions"] = ["TableName"]
        metrics[name] = entry

    for name, (stats, unit) in _OPERATION_METRICS.items():
        by_operation = {}
        for dims in operation_combos.get(name, []):
            op = _dim_label(dims, "Operation")
            per_stat = {}
            for stat in stats:
                per_stat[stat] = dict(fetched[("op", name, op, stat)], unit="Count" if stat == "SampleCount" else unit)
            by_operation[op] = per_stat
        entry = {**_unit_fields(unit), "dimensions": ["TableName", "Operation"], "by_operation": by_operation,
                 "dimension_discovery": discovery.get(name)}
        if not by_operation:
            # [완전성] ListMetrics 실패(권한/스로틀)와 '조합 미발행(트래픽 없음)' 을 구분한다.
            if (discovery.get(name) or {}).get("status") == "error":
                entry["status"] = "discovery_error"
                entry["note"] = ("ListMetrics 실패로 TableName+Operation 조합을 확인하지 못했다 — "
                                 "미발행(해당 없음)이 아니라 미확인이다.")
            else:
                entry["status"] = "no_data"
                entry["note"] = "ListMetrics 에 TableName+Operation 조합이 없다. 트래픽 부재나 기능 미설정의 증거는 아니다."
        else:
            primary = stats[0]
            ok_values = [v[primary]["value"] for v in by_operation.values()
                         if v[primary].get("status") == "ok"]
            entry["status"] = _summary_status(by_operation, discovery.get(name))
            if ok_values:
                if primary == "Sum":
                    entry["total_sum"] = finite(round(sum(ok_values), 4)) if entry["status"] == "ok" else None
                    if entry["total_sum"] is None:
                        entry["status"] = "partial"
                    entry["observed_operation_sum"] = finite(round(sum(ok_values), 4))
                    entry["observed_sum_is_sample"] = entry["status"] != "ok"
                    entry["aggregation"] = "operation_sum_of_window_sums"
                else:
                    entry["worst_operation_value"] = round(max(ok_values), 4)
                    entry["aggregation"] = "max_over_operations(per-operation %s)" % primary
                    entry["note"] = ("Operation 별 %s 를 합산하지 않는다 — 평균/백분위는 "
                                     "요청 수 가중이 필요하므로 최악 Operation 값만 제시한다." % primary)
            if (discovery.get(name) or {}).get("truncated"):
                entry["partial"] = True
                entry["partial_reason"] = "Operation 조합이 상한에 도달해 일부 Operation 이 빠졌다(합계는 하한)."
        entry["operation_rows"] = [{"operation": op, "statistics": stats} for op, stats in by_operation.items()]
        metrics[name] = entry

    metrics["SuccessfulRequestSummary"] = successful_request_summary(metrics.get("SuccessfulRequestLatency"))

    for name, (stats, unit) in _SOURCE_METRICS.items():
        by_source = {}
        for dims in source_combos.get(name, []):
            src = _dim_label(dims, "Source")
            by_source[src] = {stat: fetched[("src", name, src, stat)] for stat in stats}
        entry = {**_unit_fields(unit), "dimensions": ["TableName", "Source"], "by_source": by_source,
                 "dimension_discovery": discovery.get(name + "_by_source"),
                 "note": ("Source 차원은 고객 쓰기(Customer)와 글로벌 테이블 복제 유입 쓰기(GlobalTable)를 "
                          "분리한다. TableName 단독 값은 두 경로의 합이므로 Source 별 값과 더하면 이중 계상이다.")}
        if by_source:
            entry["status"] = _summary_status(by_source, entry.get("dimension_discovery"))
        elif (discovery.get(name + "_by_source") or {}).get("status") == "error":
            entry["status"] = "discovery_error"
            entry["note"] += " ListMetrics 실패로 Source 조합을 확인하지 못했다 — 미적용이 아니라 미확인이다."
        else:
            entry["status"] = "unknown"
            entry["note"] += " 이 테이블에는 Source 조합이 발행되지 않는다(글로벌 테이블 미구성 추정) — 미발행은 기능 미설정의 증거가 아니며 미확인이다."
        metrics[name + "_by_source"] = entry

    read_throttle = metrics["ReadThrottleEvents"]
    write_throttle = metrics["WriteThrottleEvents"]
    if read_throttle.get("status") == "error" or write_throttle.get("status") == "error":
        throttle = {"total_throttles": None, "severity": "UNKNOWN",
                    "note": "Throttle 메트릭 조회 실패 — 값 미확인(0 아님)"}
    elif read_throttle.get("status") != "ok" and write_throttle.get("status") != "ok":
        throttle = {"total_throttles": None, "severity": "UNKNOWN",
                    "note": "Throttle 데이터포인트 없음 — 0 으로 단정하지 않는다"}
    else:
        # [CWV-004][FullScan3x B4-S03] 한쪽(read 또는 write)만 ok 이면 결측 방향을 0 으로 더해 '완전한 total' 로
        #   오인하지 않는다. 관측된 방향만 합산하고 partial 여부/관측 방향/하한 여부를 함께 보고한다.
        _r_ok = read_throttle.get("status") == "ok"
        _w_ok = write_throttle.get("status") == "ok"
        _observed = [d for d, ok in (("read", _r_ok), ("write", _w_ok)) if ok]
        total = ((read_throttle.get("value", 0) or 0) if _r_ok else 0) + \
                ((write_throttle.get("value", 0) or 0) if _w_ok else 0)
        _partial = not (_r_ok and _w_ok)
        throttle = {
            "total_throttles": finite(round(total, 4)),
            "partial": _partial,
            "observed_directions": _observed,
            "lower_bound": _partial,
            "severity": "UNKNOWN" if finite(total) is None else "CRITICAL" if total > 100 else "WARNING" if total > 10 else ("UNKNOWN" if _partial else "OK"),
            "window_minutes": period_minutes,
            "causes": {name: metrics[name] for name in (
                "ReadProvisionedThroughputThrottleEvents", "WriteProvisionedThroughputThrottleEvents",
                "ReadKeyRangeThroughputThrottleEvents", "WriteKeyRangeThroughputThrottleEvents",
                "ReadMaxOnDemandThroughputThrottleEvents", "WriteMaxOnDemandThroughputThrottleEvents",
                "ReadAccountLimitThrottleEvents", "WriteAccountLimitThrottleEvents")},
            "note": ("원인별 스로틀(파티션/온디맨드 상한/프로비저닝/계정 한도)은 각기 다른 조치를 요구한다. "
                     "ThrottledRequests(요청 단위)와 Read/WriteThrottleEvents(이벤트 단위)는 서로 다른 지표다."),
        }
        # [완전성] 원인별 합과 총합의 차이를 명시한다. 총합만 보고 '용량 부족' 으로 단정하는 오진 방지.
        _cause_sum, _cause_unknown = 0.0, []
        for cause_name, cause in throttle["causes"].items():
            if cause.get("status") == "ok":
                _cause_sum += cause.get("value") or 0
            else:
                _cause_unknown.append(cause_name)
        compared = [read_throttle, write_throttle, *throttle["causes"].values()]
        signatures = [entry.get("coverage_signature") for entry in compared]
        coverage_aligned = all(isinstance(sig, str) and sig for sig in signatures) and len(set(signatures)) == 1
        comparison_complete = (not bool(_partial or _cause_unknown) and coverage_aligned
                               and finite(total) is not None and finite(_cause_sum) is not None)
        difference = finite(round(total - _cause_sum, 4))
        throttle["cause_breakdown"] = {
            "observed_cause_sum": finite(round(_cause_sum, 4)),
            "unattributed": difference if comparison_complete and difference is not None and difference >= 0 else None,
            "observed_difference": difference,
            "comparison_complete": comparison_complete,
            "coverage_aligned": coverage_aligned,
            "difference_is_unattributed_count": comparison_complete and difference is not None and difference >= 0,
            "unknown_cause_metrics": _cause_unknown,
            "note": ("원인별 지표가 결측인 항목은 0 으로 더하지 않았다. 같은 시간 표본 범위가 확인된 경우에만 "
                     "비교하며 음수 차이는 원인 겹침/비동기 관측 후보이지 미귀속 건수가 아니다. "
                     "unattributed 는 관측 표본의 차이이며 창 전체 원인 분해를 증명하지 않는다. "
                     "결측을 0 으로 단정하지 않는다. KeyRange 계열의 키 후보는 별도 Contributor Insights로 좁힌다."),
        }
    metrics["ThrottleStatus"] = throttle

    # Optional encryption/TTL/warm evidence can be missing independently of billing metadata.
    authoritative_mode = ((context or {}).get("billing_mode") or (context or {}).get("billing_mode_inferred")) if (context or {}).get("billing_mode_status") == "ok" else None
    capacity = {}
    for direction, consumed_key, provisioned_key, ondemand_key in (
        ("read", "ConsumedReadCapacityUnits", "ProvisionedReadCapacityUnits", "OnDemandMaxReadRequestUnits"),
        ("write", "ConsumedWriteCapacityUnits", "ProvisionedWriteCapacityUnits", "OnDemandMaxWriteRequestUnits"),
    ):
        consumed = metrics[consumed_key]
        provisioned = metrics[provisioned_key]
        if consumed.get("status") != "ok":
            capacity[direction] = {"status": consumed.get("status"), "note": "소비 용량 데이터 없음"}
        elif provisioned.get("status") == "ok" and provisioned.get("value", 0) > 0 and (consumed.get("covered_seconds") or 0) > 0:
            covered = consumed.get("covered_seconds") or 0
            capacity[direction] = {
                "status": "ok",
                "utilization_percent": round(consumed["value"] * 100.0 / (provisioned["value"] * covered), 2),
                "consumed_units_window_sum": consumed["value"],
                "provisioned_units_per_second_avg": provisioned["value"],
                "covered_seconds": covered,
                "formula": "consumed_window_sum / (provisioned_avg_per_second * covered_seconds) * 100",
                "approximate": True,
                "alignment_note": "서로 다른 period 평균값으로 계산한 근사치이며 burst/시점별 capacity 변경을 확정하지 않는다.",
            }
            estimate = finite(capacity[direction]["utilization_percent"])
            signature_match = (provisioned.get("coverage_signature")
                               == consumed.get("coverage_signature"))
            capacity[direction]["coverage_signature_match"] = signature_match
            if not signature_match or estimate is None:
                # 표본 구간이 다르면 창 전체 사용률로 단정할 수 없다. 그렇다고 수치를 지우면
                # 진단 가치가 사라지므로 값은 관측 표본 기준 근사치로 유지하고 status 와
                # 근거 문구로 한계를 공시한다(유한하지 않으면 None, 0 으로 대체하지 않는다).
                capacity[direction]["status"] = "partial"
                capacity[direction]["sample_estimate_percent"] = estimate
                capacity[direction]["utilization_percent"] = estimate
                capacity[direction]["partial_reason"] = (
                    "consumed/provisioned 의 표본 구간(coverage_signature)이 달라 창 전체 "
                    "사용률이 아니다 — 관측된 표본 구간 기준 근사치다."
                    if not signature_match else
                    "사용률이 유한한 수치가 아니다 — 0 으로 대체하지 않고 None 으로 남긴다.")
        else:
            covered = consumed.get("covered_seconds") or 0
            capacity[direction] = {
                "status": "not_applicable" if authoritative_mode == "PAY_PER_REQUEST" else "unknown",
                "consumed_units_window_sum": consumed["value"],
                "covered_seconds": covered,
                "on_demand_max_request_units": metrics[ondemand_key],
                "note": ("Provisioned 용량 지표 미확인. 과금 모드 권위 확인 전에는 온디맨드로 단정하지 않는다. 온디맨드에서는 "
                         "사용률 대신 OnDemandMax*RequestUnits 상한과 "
                         "*MaxOnDemandThroughputThrottleEvents 를 본다."),
            }
            # [완전성] 추정(지표 결측)과 권위 있는 사실(DescribeTable)을 구분한다. PROVISIONED 테이블인데
            #   지표가 결측이면 '온디맨드' 로 오진해 잘못된 조치(온디맨드 상한 조정)를 권고하게 된다.
            if authoritative_mode == "PROVISIONED":
                capacity[direction]["status"] = "provisioned_metric_missing"
                capacity[direction]["billing_mode_authoritative"] = authoritative_mode
                capacity[direction]["note"] = ("DescribeTable 은 PROVISIONED 인데 Provisioned 용량 지표가 "
                                               "결측이다 — 온디맨드가 아니라 지표 미수신/권한 문제를 먼저 "
                                               "확인해야 한다(사용률 미산출).")
            elif authoritative_mode:
                capacity[direction]["billing_mode_authoritative"] = authoritative_mode
        if authoritative_mode and "billing_mode_authoritative" not in capacity[direction]:
            capacity[direction]["billing_mode_authoritative"] = authoritative_mode
    metrics["CapacityUtilization"] = capacity

    # [완전성] TTL 삭제 지표의 결측은 'TTL 미설정이라 당연히 미발행' 과 'TTL 활성인데 삭제 없음' 이
    #   전혀 다른 의미다. DescribeTimeToLive 결과와 교차해 어느 쪽인지 남긴다.
    ttl_context = (context or {}).get("time_to_live")
    if ttl_context:
        ttl_metric = metrics.get("TimeToLiveDeletedItemCount", {})
        ttl_state = ttl_context.get("ttl_status")
        interpretation = {"ttl_status": ttl_state, "attribute_name": ttl_context.get("attribute_name")}
        if ttl_context.get("status") != "ok":
            interpretation["interpretation"] = "TTL 상태 미확인 — 결측의 의미를 단정할 수 없다."
        elif ttl_metric.get("status") == "ok":
            interpretation["interpretation"] = "관측 창의 실제 삭제 건수다(백그라운드 처리 완료분). 현재 TTL 상태는 별도 시점의 구성 정보다."
        elif ttl_state == "DISABLED":
            interpretation["interpretation"] = ("TTL 이 비활성이라 지표 미발행이 정상이다 — '삭제 0건' 이 "
                                                "아니라 해당 없음이다.")
        elif ttl_state not in ("ENABLED", "ENABLING", "DISABLING"):
            interpretation["interpretation"] = "TTL 상태 필드 미확인: 비활성이나 삭제 0으로 단정하지 않는다."
        else:
            interpretation["interpretation"] = ("TTL 은 활성 또는 전환 상태(%s)인데 창 안에 삭제 데이터포인트가 없다 — "
                                                "만료 대상이 없었거나 백그라운드 처리가 아직 끝나지 않았다."
                                                % ttl_state)
        metrics["TimeToLiveDeletedItemCount_context"] = interpretation

    result = {
        "table_name": table_name,
        "period_minutes": period_minutes,
        "observation": _observation(start, end),
        "metrics": metrics,
        "dimension_discovery": discovery,
        "excluded": {
            "UserErrors": "차원 없는 계정+리전 집계 지표 — get_dynamodb_account_metrics 사용",
            "ReturnedBytes": "Operation+StreamLabel+TableName(Streams) 지표 — get_dynamodb_stream_metrics 사용",
            "ReturnedRecordsCount": "Operation+StreamLabel+TableName(Streams) 지표 — get_dynamodb_stream_metrics 사용",
        },
        "aggregation_warning": ("FaultInjectionServiceInducedErrors 는 SystemErrors 의 부분집합이므로 "
                                "두 값을 더하면 이중 계상이다(공식 문서)."),
        "cost_note": ("ListMetrics 요청 + GetMetricData(요청 메트릭 수 기준) 모두 과금된다. 온디맨드 조회도 "
                      "무료가 아니다. include_table_context=True 면 DescribeTable/DescribeTimeToLive "
                      "각 1회가 추가된다(테이블 수에 비례하지 않는 고정 2회). "
                      "include_autoscaling_config=True(기본 꺼짐) 면 DescribeScalableTargets 와 "
                      "대상 보유 리소스별 DescribeScalingPolicies 가 추가된다. 정상 경로는 1 + 리소스수"
                      "(최대 %d)회이고, 페이지네이션을 포함한 최악 상한은 %d회다(실제 수행 횟수는 "
                      "autoscaling_config.api_calls 에 기록된다). "
                      "include_kinesis_destination=True(기본 꺼짐) 면 "
                      "DescribeKinesisStreamingDestination 이 정확히 1회 추가된다."
                      % (_AAS_MAX_POLICY_CALLS, _AAS_MAX_API_CALLS)),
    }
    if include_kinesis_destination:
        result["kinesis_destination"] = _describe_kinesis_destination(table_name)
    else:
        result["kinesis_destination"] = {
            "status": "skipped", "kinesis_destination_state": "unknown",
            "note": ("include_kinesis_destination=False(기본) — DescribeKinesisStreamingDestination 을 "
                     "호출하지 않았다. 연동 상태를 모르는 상태이며 '연동 없음' 이 아니다.")}
    if include_autoscaling_config:
        gsis = (context or {}).get("global_secondary_indexes") or []
        result["autoscaling_config"] = _describe_autoscaling_config(
            table_name, [g.get("index_name") for g in gsis],
            billing_mode=(context or {}).get("billing_mode"))
    else:
        result["autoscaling_config"] = {
            "status": "skipped", "autoscaling_state": "unknown",
            "note": ("include_autoscaling_config=False(기본) — DescribeScalableTargets/"
                     "DescribeScalingPolicies 를 호출하지 않았다. 자동 확장 Min/Max·목표 사용률을 "
                     "모르는 상태이며 '자동 확장 없음' 이 아니다.")}
    if context is not None:
        result["table_context"] = context
        if context.get("status") == "ok":
            gsis = context.get("global_secondary_indexes") or []
            result["gsi_drilldown"] = {
                "index_names": [g.get("index_name") for g in gsis],
                "backfilling_indexes": [g.get("index_name") for g in gsis if g.get("backfilling")],
                "note": ("TableName 단독 지표에는 GSI 소비/스로틀이 포함되지 않는다(공식 문서) — "
                         "GSI 귀속은 get_dynamodb_gsi_metrics 로 분리 조회해야 한다. LSI 는 전용 차원이 "
                         "없어 CloudWatch 로 분리할 수 없다(테이블 값에 포함)."),
            }
    else:
        result["table_context"] = {"status": "skipped",
                                   "note": ("include_table_context=False — 과금 모드/TTL/GSI 백필 여부를 "
                                            "확인하지 않았다. Provisioned 결측을 온디맨드로 단정할 수 없다.")}
    result["decision_evidence"] = {"encryption_access": encryption_decision(
        (context or {}).get("encryption_evidence"))}
    for _entry in metrics.values():
        # 데이터포인트가 없는 지표는 'value' 키 자체를 내보내지 않는다 — 소비측에서
        # value 를 0 으로 읽어 '부하 없음' 으로 오독하는 것을 막는다. _fetch 원시 계층은
        # value=None 을 그대로 유지하므로(기존 계약) 표면 출력만 키를 제거하고
        # value_known=False 로 미조회 사실을 공시한다. 0 으로 대체하지 않는다.
        if (isinstance(_entry, dict) and _entry.get("status") == "no_data"
                and "value" in _entry and _entry["value"] is None):
            _entry.pop("value")
            _entry["value_known"] = False
    _lm_pages = [m.get("list_metrics_pages") for m in discovery.values() if isinstance(m, dict)]
    result["cost"] = {
        "get_metric_data_attempts": fetch_calls.get("get_metric_data_attempts"),
        "get_metric_data_chunks": fetch_calls.get("chunks"),
        "get_metric_data_pages": fetch_calls.get("pages"),
        "metric_queries": fetch_calls.get("metric_queries"),
        "list_metrics_pages": sum(p for p in _lm_pages if isinstance(p, int)),
        "list_metrics_pages_complete": all(isinstance(p, int) for p in _lm_pages),
        "describe_calls": {
            "describe_table": 1 if context is not None else 0,
            "describe_time_to_live": 1 if context is not None else 0,
            "describe_kinesis_streaming_destination": 1 if include_kinesis_destination else 0,
            "autoscaling": (result["autoscaling_config"].get("api_calls")
                            if isinstance(result.get("autoscaling_config"), dict) else None),
        },
        "local_max_per_tool_call": {
            "queries_per_get_metric_data": _MAX_QUERIES_PER_CALL,
            "pages_per_chunk": _MAX_PAGES,
            "list_metrics_pages_per_metric": _MAX_PAGES,
            "dimension_combos": _MAX_DIMENSION_COMBOS,
            "autoscaling_api_calls": _AAS_MAX_API_CALLS,
        },
        "note": ("이 호출 1회의 실제 API 시도 수(실패 포함)와 로컬 상한이다. 계정/리전 단위 누적 "
                 "예산은 이 도구가 측정하지 않는다 — 프로세스·파드 간 공유 카운터가 없어 전역 "
                 "누적치를 만들어 보고하지 않는다. botocore 표준 재시도(total_max_attempts=%d)는 "
                 "SDK 계층에서 일어나므로 실제 HTTP 요청 수는 이 값보다 클 수 있다."
                 % _AWS_CONFIG.retries["total_max_attempts"]),
    }
    result["status"] = _summary_status(metrics, discovery, context,
                                       result["autoscaling_config"],
                                       result["kinesis_destination"])
    return result


@tool
def get_dynamodb_account_metrics(period_minutes: int = 30, include_limits: bool = True) -> dict:
    """차원이 없는 DynamoDB 계정+리전 단위 지표를 조회합니다.

    UserErrors(HTTP 400 집계), AccountMaxReads/Writes, AccountMaxTableLevelReads/Writes,
    Account/MaxProvisionedTable 사용률이 대상입니다. 테이블 단위로 쪼갤 수 없는 지표이므로
    특정 테이블의 책임으로 해석하면 안 됩니다.

    include_limits=True(기본)면 DescribeLimits 를 1회 호출해 계정/테이블 프로비저닝 용량 한도를
    직접 읽습니다. CloudWatch AccountMax* 는 창 안에 데이터포인트가 없으면 결측이지만 한도 자체는
    DescribeLimits 로 항상 확인할 수 있어, '한도 미확인' 과 '한도 여유 있음' 을 구분할 수 있습니다.
    """
    invalid = _validate_window(period_minutes)
    if invalid:
        return invalid
    if type(include_limits) is not bool:
        return {"status": "invalid_argument", "invalid_parameter": "include_limits"}
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    queries = [((name, stat), name, [], stat)
               for name, (stats, _unit) in _ACCOUNT_METRICS.items() for stat in stats]
    fetch_calls = {}
    fetched = _fetch(cw, queries, start, end, fetch_calls)
    metrics = {}
    for name, (stats, unit) in _ACCOUNT_METRICS.items():
        metrics[name] = {**_unit_fields(unit), "dimensions": [],
                         "statistics": {stat: fetched[(name, stat)] for stat in stats}}
    out = {
        "scope": "account+region",
        "region": os.getenv("AWS_REGION", "ap-northeast-2"),
        "period_minutes": period_minutes,
        "observation": _observation(start, end),
        "metrics": metrics,
        "note": ("UserErrors 는 ProvisionedThroughputExceededException(ThrottledRequests)과 "
                 "ConditionalCheckFailedException(ConditionalCheckFailedRequests)을 제외한 "
                 "HTTP 400 집계이며, 테이블/Operation 차원으로 발행되지 않는다."),
        "usage_metrics_note": ("공식 'Usage metrics' 절의 AccountProvisionedRead/WriteCapacityUnits, TableCount 는 "
                               "이 도구에서 조회하지 않는다 — 해당 절이 네임스페이스와 차원을 명시하지 않아 임의 배선이 "
                               "불가하다. 네임스페이스를 응답에서 해석하는 별도 opt-in 도구 "
                               "get_dynamodb_usage_quota_metrics 를 사용한다."),
        "cost_note": ("GetMetricData 요청 메트릭 수 기준 과금(온디맨드 조회도 과금)."
                      + (" DescribeLimits 1회가 추가된다(분당 1회 호출 제한)." if include_limits else "")),
    }
    if include_limits:
        limits = _describe_account_limits()
        out["account_limits"] = limits
        # [완전성] 지표 결측과 '한도에 여유' 는 다른 사실이다. 한도 원값을 함께 제시해, 사용률 지표가
        #   결측인 구간에서도 계정 한도 병목 여부를 판단할 근거를 남긴다.
        util_read = metrics["AccountProvisionedReadCapacityUtilization"]["statistics"].get("Maximum", {})
        util_write = metrics["AccountProvisionedWriteCapacityUtilization"]["statistics"].get("Maximum", {})
        out["account_limit_cross_check"] = {
            "limits_status": limits.get("status"),
            "read_utilization_max_percent": util_read.get("value") if util_read.get("status") == "ok" else None,
            "write_utilization_max_percent": util_write.get("value") if util_write.get("status") == "ok" else None,
            "utilization_status": {"read": util_read.get("status"), "write": util_write.get("status")},
            "note": ("사용률 지표가 결측이면 백분율은 None 이며 0% 가 아니다. 한도는 프로비저닝 전용이라 "
                     "온디맨드 테이블의 상한(AccountMaxTableLevelReads/Writes, 테이블별 OnDemandMax*)과 "
                     "다른 축이다. AccountLimit 계열 스로틀은 테이블 지표에서 확인한다."),
        }
    else:
        out["account_limits"] = {"status": "skipped",
                                 "note": "include_limits=False — DescribeLimits 미호출(한도 미확인)."}
    out["cost"] = {
        "get_metric_data_attempts": fetch_calls.get("get_metric_data_attempts"),
        "get_metric_data_chunks": fetch_calls.get("chunks"),
        "get_metric_data_pages": fetch_calls.get("pages"),
        "metric_queries": fetch_calls.get("metric_queries"),
        "list_metrics_pages": 0,
        "list_metrics_pages_complete": True,
        "describe_calls": {"describe_limits": 1 if include_limits else 0},
        "local_max_per_tool_call": {
            "queries_per_get_metric_data": _MAX_QUERIES_PER_CALL,
            "pages_per_chunk": _MAX_PAGES,
            "describe_limits_calls": 1,
        },
        "note": ("이 호출 1회의 실제 API 시도 수(실패 포함)와 로컬 상한이다. DescribeLimits 의 "
                 "분당 1회 권고는 공시만 하며 호출 간격 제한은 현재 구현되어 있지 않다(호출마다 "
                 "새 client 라 계정을 식별하는 안전한 캐시 키가 없다). 계정 단위 누적 예산은 "
                 "측정하지 않는다 — 전역 카운터를 만들어 허위 보고하지 않는다. botocore 재시도"
                 "(total_max_attempts=%d)는 SDK 계층에서 일어난다."
                 % _AWS_CONFIG.retries["total_max_attempts"]),
    }
    out["status"] = _summary_status(metrics, out.get("account_limits"))
    return out


def _collect_gsi_metrics(cw, table_name, index_name, start, end):
    """단일 GSI 의 지표 묶음을 조회한다(차원: TableName+GlobalSecondaryIndexName[, Source])."""
    dims = [{"Name": "GlobalSecondaryIndexName", "Value": index_name},
            {"Name": "TableName", "Value": table_name}]
    queries = [(name, name, dims, stats[0]) for name, (stats, _unit) in _GSI_METRICS.items()]
    source_combos, discovery = {}, {}
    for name, (stats, _unit) in _SOURCE_METRICS.items():
        combos, meta = _discover_combos(cw, name, dims,
                                        ["TableName", "GlobalSecondaryIndexName", "Source"])
        source_combos[name] = combos
        discovery[name + "_by_source"] = meta
        for combo in combos:
            src = _dim_label(combo, "Source")
            for stat in stats:
                queries.append((("src", name, src, stat), name, combo, stat))
    fetched = _fetch(cw, queries, start, end)
    metrics = {}
    for name, (_stats, unit) in _GSI_METRICS.items():
        entry = dict(fetched[name])
        entry.update(_unit_fields(unit))
        entry["dimensions"] = ["TableName", "GlobalSecondaryIndexName"]
        metrics[name] = entry
    for name, (stats, unit) in _SOURCE_METRICS.items():
        by_source = {}
        for combo in source_combos.get(name, []):
            src = _dim_label(combo, "Source")
            by_source[src] = {stat: fetched[("src", name, src, stat)] for stat in stats}
        entry = {**_unit_fields(unit), "dimensions": ["TableName", "GlobalSecondaryIndexName", "Source"],
                 "by_source": by_source, "dimension_discovery": discovery.get(name + "_by_source"),
                 "note": "GSI 쓰기 소비를 고객 쓰기와 글로벌 테이블 복제 유입 쓰기로 분리한다."}
        if by_source:
            entry["status"] = _summary_status(by_source, entry.get("dimension_discovery"))
        elif (discovery.get(name + "_by_source") or {}).get("status") == "error":
            entry["status"] = "discovery_error"
            entry["note"] += " ListMetrics 실패로 Source 조합 미확인 — 미적용이 아니라 미확인이다."
        else:
            entry["status"] = "unknown"
            entry["note"] += " 이 GSI 에는 Source 조합이 발행되지 않는다 — 미발행은 기능 미설정의 증거가 아니며 미확인이다."
        metrics[name + "_by_source"] = entry
    return metrics, discovery


def _discover_gsi_names(cw, table_name, context):
    """조회할 GSI 목록을 정한다. DescribeTable(권위) 우선, 실패 시 ListMetrics 발행 조합으로 대체."""
    if (context or {}).get("gsi_inventory_status") == "ok":
        names = [g.get("index_name") for g in (context.get("global_secondary_indexes") or [])
                 if g.get("index_name")]
        return names, {"source": "describe_table", "status": "ok", "discovered": len(names)}
    combos, meta = _discover_combos(cw, "ConsumedWriteCapacityUnits",
                                    [{"Name": "TableName", "Value": table_name}],
                                    ["TableName", "GlobalSecondaryIndexName"])
    names = sorted({_dim_label(c, "GlobalSecondaryIndexName") for c in combos} - {None})
    info = dict(meta, source="cloudwatch_list_metrics", discovered=len(names),
                fallback_reason=(context or {}).get("error") or "DescribeTable 미사용/실패")
    info["note"] = ("DescribeTable 을 쓰지 못해 ListMetrics 발행 조합으로 GSI 를 추정했다 — 트래픽이 없는 "
                    "GSI 는 목록에 나타나지 않으므로 전수 목록이 아니다.")
    return names, info


@tool
def get_dynamodb_gsi_metrics(table_name: str, index_name: str = None, period_minutes: int = 30,
                             max_indexes: int = _MAX_GSI_PER_CALL) -> dict:
    """GSI(Global Secondary Index) 지표를 TableName+GlobalSecondaryIndexName 차원으로 조회합니다.

    GSI 는 테이블과 별도의 처리량을 가지며 독립적으로 스로틀됩니다. TableName 단독 차원 값에는
    GSI 소비량이 포함되지 않으므로(공식 문서) 테이블 지표와 합산해 해석하면 안 됩니다.

    index_name 을 생략하면 DescribeTable 로 이 테이블의 GSI 를 모두 찾아(실패 시 ListMetrics 발행
    조합으로 대체) max_indexes 범위 안에서 전부 조회합니다 — 어느 GSI 가 병목인지 모르는 상태에서
    인덱스 이름을 미리 알아야 하는 공백을 없앱니다. DescribeTable 이 가능하면 인덱스별 백필 상태
    (Backfilling)와 용량 설정을 함께 돌려주어 OnlineIndexPercentageProgress 결측도 해석됩니다.
    """
    invalid = (_validate_target(table_name=table_name, index_name=index_name)
               or _validate_window(period_minutes))
    if invalid:
        return dict(invalid, table_name=table_name if isinstance(table_name, str) else None)
    if (not isinstance(max_indexes, int) or isinstance(max_indexes, bool)
            or not 1 <= max_indexes <= 50):
        return {"status": "invalid_argument", "invalid_parameter": "max_indexes",
                "expected": "1..50 정수", "value": max_indexes}
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    context = _describe_table_context(table_name, include_ttl=False)
    index_context = {}
    if context.get("gsi_inventory_status") == "ok":
        index_context = {g.get("index_name"): g for g in (context.get("global_secondary_indexes") or [])}

    if index_name:
        targets = [index_name]
        selection = {"source": "parameter", "status": "ok", "discovered": 1}
        truncated = False
    else:
        discovered, selection = _discover_gsi_names(cw, table_name, context)
        targets = discovered[:max_indexes]
        truncated = len(discovered) > max_indexes

    by_index, discovery = {}, {}
    for target in targets:
        metrics, index_discovery = _collect_gsi_metrics(cw, table_name, target, start, end)
        entry = {"metrics": metrics, "dimension_discovery": index_discovery}
        if target in index_context:
            entry["index_context"] = index_context[target]
            progress = metrics.get("OnlineIndexPercentageProgress", {})
            if index_context[target].get("backfilling") and progress.get("status") != "ok":
                entry["backfill_note"] = ("DescribeTable 은 백필 진행 중(Backfilling=true)인데 "
                                          "OnlineIndexPercentageProgress 가 결측이다 — '진행 없음' 이 아니라 "
                                          "지표 미수신이다.")
            elif index_context[target].get("backfilling") is False and progress.get("status") == "ok":
                entry["backfill_note"] = ("백필은 끝났고(Backfilling=false) 진행률 지표는 과거 창의 값이다 — "
                                          "현재 진행 중으로 읽지 않는다.")
        elif not index_name:
            entry["index_context"] = {"status": "unavailable",
                                      "note": "DescribeTable 결과에 이 인덱스가 없다(지표 조합으로만 발견)."}
        by_index[target] = entry
        discovery[target] = index_discovery

    out = {
        "table_name": table_name,
        "period_minutes": period_minutes,
        "observation": _observation(start, end),
        "by_index": by_index,
        "index_selection": dict(selection, requested=index_name, examined=len(targets),
                                cap=max_indexes, truncated=truncated or selection.get("truncated", False)),
        "table_context": context,
        "excluded": dict(_ALWAYS_ZERO_NOTE),
        "note": ("WriteAccountLimitThrottleEvents 는 공식 문서상 TableName 차원만 발행되어 GSI 조회 대상에서 "
                 "제외한다. LSI 는 전용 차원이 없어 분리 조회가 불가능하며 테이블 값에 포함된다."),
        "cost_note": ("GetMetricData 요청 메트릭 수 기준 과금 + 인덱스당 ListMetrics(Source 조합 확인). "
                      "DescribeTable 1회가 추가된다."),
    }
    if truncated:
        out["truncated_note"] = ("GSI 가 max_indexes(%d)보다 많아 일부만 조회했다 — 전수가 아니다." % max_indexes)
    if index_name:
        # 단일 인덱스 호출의 기존 출력 계약(index_name/metrics/dimension_discovery)을 유지한다.
        out["index_name"] = index_name
        out["metrics"] = by_index[index_name]["metrics"]
        out["dimension_discovery"] = discovery[index_name]
    elif not targets:
        out["status"] = "not_applicable"
        out["note"] = ("이 테이블에서 GSI 를 찾지 못했다 — DescribeTable 결과에 GSI 가 없거나 "
                       "(대체 경로일 때) GSI 차원 지표가 발행되지 않았다. 0 이 아니라 해당 없음/미확인이다.")
    else:
        out["status"] = "ok"
    if targets:
        out["status"] = _summary_status(by_index, context, out["index_selection"])
    elif selection.get("source") != "describe_table" or selection.get("status") not in {"ok", "not_applicable"}:
        out["status"] = "discovery_error" if selection.get("status") == "error" else "unknown"
    return out


_USAGE_METRIC_NAMES = tuple(_ACCOUNT_USAGE_METRICS)
_USAGE_ENABLE_ENV = "DBOPS_DDB_USAGE_METRICS"


def _get_service_quotas_client():
    return boto3.client("service-quotas", region_name=os.getenv("AWS_REGION", "ap-northeast-2"), config=_AWS_CONFIG)



def _quota_metadata(quota):
    """Metadata from the same ListServiceQuotas response, never a utilization verdict."""
    value = quota.get("Value")
    value = finite(value) if type(value) in (int, float) else None
    if value is not None and value < 0:
        value = None
    unit = quota.get("Unit")
    if not isinstance(unit, str) or not 1 <= len(unit) <= 64 or any(ord(c) < 32 for c in unit):
        unit = None
    adjustable = quota.get("Adjustable")
    adjustable = adjustable if type(adjustable) is bool else None
    global_quota = quota.get("GlobalQuota")
    global_quota = global_quota if type(global_quota) is bool else None
    level = quota.get("QuotaAppliedAtLevel")
    level = level if level in ("ACCOUNT", "RESOURCE", "ALL") else None
    known = (value is not None, unit is not None, adjustable is not None)
    return {"status": "ok" if all(known) else ("partial" if any(known) else "unknown"),
        "value": value, "unit": unit, "adjustable": adjustable,
        "global_quota": global_quota, "applied_at_level": level,
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "utilization_computed": False,
        "note": "ListServiceQuotas current metadata only. Adjustable does not guarantee approval; scope/unit/time alignment is required for usage comparison."}


def _resolve_usage_metric_sources(quotas_client):
    """ServiceQuotas ListServiceQuotas 응답의 UsageMetric 에서 네임스페이스·차원·권장 통계를 얻는다.

    공식 MetricInfo 구조: MetricNamespace / MetricName / MetricDimensions / MetricStatisticRecommendation.
    네임스페이스를 코드에 하드코딩하지 않기 위한 유일한 공식 경로다.
    """
    resolved = _BoundedList()
    seen = set()
    try:
        paginator = quotas_client.get_paginator("list_service_quotas")
        for page in _bounded_pages(paginator.paginate(ServiceCode="dynamodb")):
            quotas = page.get("Quotas", [])
            if not isinstance(quotas, list):
                raise ValueError("INVALID_QUOTA_LIST")
            if len(quotas) > _MAX_ROWS_PER_PAGE:
                resolved.issues.append("PAGE_ROW_CAP")
            for quota in quotas[:_MAX_ROWS_PER_PAGE]:
                if not isinstance(quota, dict):
                    resolved.issues.append("INVALID_QUOTA"); continue
                info = quota.get("UsageMetric") or {}
                if not isinstance(info, dict):
                    resolved.issues.append("INVALID_USAGE_METRIC"); continue
                name, namespace = info.get("MetricName"), info.get("MetricNamespace")
                if not name and not namespace:
                    continue
                stat = info.get("MetricStatisticRecommendation") or "Maximum"
                dims = info.get("MetricDimensions") or {}
                if (not isinstance(name, str) or not 1 <= len(name) <= 255
                        or not isinstance(namespace, str) or not 1 <= len(namespace) <= 255
                        or not isinstance(stat, str) or stat not in {"Sum", "Average", "Maximum", "Minimum", "SampleCount", "p99"}
                        or not isinstance(dims, dict) or len(dims) > 30
                        or any(not isinstance(k, str) or not 1 <= len(k) <= 255
                               or not isinstance(v, str) or not 1 <= len(v) <= 1024 for k, v in dims.items())):
                    resolved.issues.append("INVALID_USAGE_METRIC"); continue
                signature = (namespace, name, tuple(sorted(dims.items())), stat)
                if signature in seen:
                    prior = next(row for row in resolved if (row["namespace"], row["metric_name"],
                        tuple((v["Name"], v["Value"]) for v in row["dimensions"]), row["recommended_statistic"]) == signature)
                    current = _quota_metadata(quota)
                    fields = ("value", "unit", "adjustable", "global_quota", "applied_at_level")
                    if prior.get("quota_code") != quota.get("QuotaCode") or any(
                            prior["quota_metadata"].get(k) != current.get(k) for k in fields):
                        prior["quota_metadata"] = dict(_quota_metadata({}), conflict=True)
                        resolved.issues.append("QUOTA_METADATA_CONFLICT")
                    continue
                seen.add(signature)
                if len(resolved) >= _MAX_DIMENSION_COMBOS:
                    resolved.issues.append("USAGE_METRIC_CAP"); return resolved
                resolved.append({"quota_name": quota.get("QuotaName"), "quota_code": quota.get("QuotaCode"),
                    "namespace": namespace, "metric_name": name,
                    "dimensions": [{"Name": k, "Value": v} for k, v in sorted(dims.items())],
                    "recommended_statistic": stat, "quota_metadata": _quota_metadata(quota)})
    except Exception as exc:
        if not resolved:
            raise
        resolved.issues.append("QUOTA_DISCOVERY_INCOMPLETE:" + type(exc).__name__)
    return resolved


@tool
def get_dynamodb_usage_quota_metrics(period_minutes: int = 30) -> dict:
    """계정 사용량/서비스 할당량 지표를 조회합니다 — 기본 비활성 opt-in(DBOPS_DDB_USAGE_METRICS=enabled).

    공식 DynamoDB 지표 페이지의 'Usage metrics' 절(AccountProvisionedReadCapacityUnits,
    AccountProvisionedWriteCapacityUnits, TableCount)은 네임스페이스와 차원을 명시하지 않습니다.
    따라서 네임스페이스를 가정하지 않고 두 공식 응답에서만 해석합니다.
      1) ServiceQuotas ListServiceQuotas(ServiceCode=dynamodb) 의 UsageMetric
         (MetricNamespace / MetricName / MetricDimensions / MetricStatisticRecommendation)
      2) CloudWatch ListMetrics(Namespace=AWS/DynamoDB) 에 해당 이름이 실제로 발행되는지 확인
    둘 다에서 확인되지 않으면 unknown 으로 반환하고 0 으로 단정하지 않습니다.
    """
    if os.getenv(_USAGE_ENABLE_ENV, "").strip().lower() != "enabled":
        return {
            "status": "disabled",
            "reason": "기본 비활성 opt-in. %s=enabled 로 명시 활성화해야 실행된다." % _USAGE_ENABLE_ENV,
            "why": ("ServiceQuotas ListServiceQuotas 와 CloudWatch ListMetrics 를 추가로 호출하므로 "
                    "상시 실행 시 API 요청 과금이 늘어난다. 네임스페이스가 공식 문서에 명시되지 않은 상태라 "
                    "기본 배선 대상이 아니다."),
        }
    invalid = _validate_window(period_minutes)
    if invalid:
        return invalid
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    resolved, resolve_error, resolve_permission = [], None, None
    try:
        resolved = _resolve_usage_metric_sources(_get_service_quotas_client())
        if getattr(resolved, "issues", []):
            resolve_error = ";".join(sorted(set(resolved.issues)))
    except Exception as exc:  # 권한/엔드포인트 문제를 결측으로 숨기지 않는다.
        resolve_error = type(exc).__name__
        resolve_permission = _permission_state(exc, ("servicequotas:ListServiceQuotas",))

    queries, planned = [], []
    for item in resolved:
        key = ("sq", item["namespace"], item["metric_name"], tuple((d["Name"], d["Value"]) for d in item["dimensions"]), item["recommended_statistic"])
        queries.append((key, item["metric_name"], item["dimensions"],
                        item["recommended_statistic"], item["namespace"]))
        planned.append(dict(item, source="service_quotas_usage_metric", key=list(key)))

    listmetrics_hits = {}
    for name in _USAGE_METRIC_NAMES:
        stats, _unit = _ACCOUNT_USAGE_METRICS[name]
        try:
            combos = _list_dimension_combos(cw, name, [], None)
        except Exception as exc:
            listmetrics_hits[name] = {"status": "error", "error": type(exc).__name__, "error_code": _aws_error_code(exc)}
            continue
        issues = sorted(set(getattr(combos, "issues", [])))
        listmetrics_hits[name] = {"status": "partial" if issues else ("ok" if combos else "unknown"),
                                  "issues": issues, "truncated": bool(issues), "cap": _MAX_DIMENSION_COMBOS,
                                  "dimension_sets": [[d["Name"] for d in c] for c in combos],
                                  "absence_interpretation": None if combos else "ListMetrics did not observe this metric; absence or zero is not established"}
        for combo in combos:
            key = ("lm", NAMESPACE, name, tuple((d["Name"], d["Value"]) for d in combo), stats[0])
            queries.append((key, name, combo, stats[0], NAMESPACE))
            planned.append({"source": "cloudwatch_list_metrics", "namespace": NAMESPACE,
                            "metric_name": name, "dimensions": combo,
                            "recommended_statistic": stats[0], "key": [str(part) for part in key]})

    if not queries:
        return {
            "status": "discovery_error" if resolve_error or any(v.get("status") == "error" for v in listmetrics_hits.values()) else "unknown",
            "region": os.getenv("AWS_REGION", "ap-northeast-2"),
            "observation": _observation(start, end),
            "resolved_usage_metrics": resolved,
            "service_quotas_error": resolve_error,
            "service_quotas_permission": resolve_permission,
            "cloudwatch_list_metrics": listmetrics_hits,
            "note": ("ServiceQuotas UsageMetric 과 CloudWatch ListMetrics 어디에서도 사용량 지표를 확인하지 "
                     "못했다. 공식 'Usage metrics' 절이 네임스페이스/차원을 명시하지 않으므로 임의 네임스페이스로 "
                     "쿼리하지 않는다 — 미확인이며 0 이 아니다."),
            "cost_note": "ListServiceQuotas + ListMetrics 호출만 발생했다.",
        }

    # [비용] ServiceQuotas 와 ListMetrics 가 같은 (namespace, metric, dimensions, stat) 을 가리키면
    #   GetMetricData 를 두 번 과금하게 된다. 중복 질의는 하나만 보내고 출처는 둘 다 기록한다.
    deduped, seen = [], {}
    for query, item in zip(queries, planned):
        signature = (query[4] if len(query) > 4 else NAMESPACE, query[1],
                     tuple(sorted((d["Name"], d["Value"]) for d in query[2])), query[3])
        if signature in seen:
            seen[signature]["duplicate_sources"].append(item["source"])
            continue
        record = {"query": query, "item": item, "duplicate_sources": []}
        seen[signature] = record
        deduped.append(record)

    fetched = _fetch(cw, [r["query"] for r in deduped], start, end)
    results = []
    for record in deduped:
        query, item = record["query"], record["item"]
        entry = {"source": item["source"], "namespace": item["namespace"],
                 "metric_name": item["metric_name"],
                 "dimensions": [d["Name"] for d in query[2]],
                 "statistic": query[3], "result": fetched[query[0]]}
        if record["duplicate_sources"]:
            entry["also_resolved_by"] = sorted(set(record["duplicate_sources"]))
        results.append(entry)
    return {
        "status": "partial" if resolve_error else _summary_status(results, listmetrics_hits),
        "region": os.getenv("AWS_REGION", "ap-northeast-2"),
        "observation": _observation(start, end),
        "deduplicated_queries": len(queries) - len(deduped),
        "resolved_usage_metrics": resolved,
        "service_quotas_error": resolve_error,
        "service_quotas_permission": resolve_permission,
        "cloudwatch_list_metrics": listmetrics_hits,
        "results": results,
        "note": ("네임스페이스와 차원은 ServiceQuotas UsageMetric 응답 또는 CloudWatch ListMetrics 결과에서만 "
                 "가져왔다(하드코딩 없음). 공식 DynamoDB 지표 페이지는 이 절의 네임스페이스를 명시하지 않는다."),
        "cost_note": "ListServiceQuotas + ListMetrics + GetMetricData 모두 과금 대상.",
    }


@tool
def get_dynamodb_vector_index_metrics(table_name: str, period_minutes: int = 30) -> dict:
    """벡터 인덱스 지표를 TableName+VectorIndexName 차원으로 조회합니다.

    VectorSearchRequestBytes(SearchVectors 처리 바이트)와 VectorWriteRequestBytes(인덱스로
    복제되는 쓰기 바이트)가 대상입니다. 벡터 인덱스를 쓰지 않는 테이블에서는 발행되지 않으므로
    ListMetrics 로 확인된 조합만 조회하고, 없으면 unknown 으로 반환합니다(0 또는 미설정의 증거가 아님).
    """
    invalid = _validate_target(table_name=table_name) or _validate_window(period_minutes)
    if invalid:
        return dict(invalid, table_name=table_name if isinstance(table_name, str) else None)
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]
    combos_by_metric = {}
    discovery = {}
    queries = []
    for name, (stats, _unit) in _VECTOR_METRICS.items():
        combos, meta = _discover_combos(cw, name, base, ["TableName", "VectorIndexName"])
        combos_by_metric[name] = combos
        discovery[name] = meta
        for combo in combos:
            index_name = _dim_label(combo, "VectorIndexName")
            for stat in stats:
                queries.append(((name, index_name, stat), name, combo, stat))
    if not queries:
        failed = {n: m for n, m in discovery.items() if m.get("status") in {"error", "partial"}}
        return {
            "table_name": table_name,
            "period_minutes": period_minutes,
            "status": "discovery_error" if failed else "unknown",
            "observation": _observation(start, end),
            "dimension_discovery": discovery,
            "note": (("ListMetrics 실패로 TableName+VectorIndexName 조합을 확인하지 못했다 — "
                      "미적용이 아니라 미확인이다.") if failed else
                     ("이 테이블에는 TableName+VectorIndexName 조합이 발행되지 않는다(벡터 인덱스 미사용 추정). "
                      "미발행은 기능 미설정의 증거가 아니며 미확인이다.")),
            "cost_note": "ListMetrics 요청만 과금됐다(GetMetricData 미호출).",
            "index_metadata_source": ("차원 수·거리 함수·백필 여부는 get_dynamodb_table_metrics(include_table_context=True).table_context.vector_index_metadata 에서 같은 DescribeTable 응답으로 제공된다(추가 호출 없음). 요청 수와 요청당 반환 결과 수는 어느 경로에도 없다."),
        }
    fetched = _fetch(cw, queries, start, end)
    by_index = {}
    for name, (stats, unit) in _VECTOR_METRICS.items():
        for combo in combos_by_metric.get(name, []):
            index_name = _dim_label(combo, "VectorIndexName")
            entry = by_index.setdefault(index_name, {})
            entry[name] = {"unit": unit, "dimensions": ["TableName", "VectorIndexName"],
                           "statistics": {stat: fetched[(name, index_name, stat)] for stat in stats}}
    return {
        "table_name": table_name,
        "period_minutes": period_minutes,
        "status": _summary_status(by_index, discovery),
        "observation": _observation(start, end),
        "dimension_discovery": discovery,
        "by_vector_index": by_index,
        "note": ("공식 문서의 'List of Available Dimensions' 표에는 VectorIndexName 이 열거되어 있지 않지만 "
                 "두 지표의 Dimensions 항목에는 TableName, VectorIndexName 으로 명시되어 있다 — 문서 내 불일치이므로 "
                 "실제 발행 조합은 ListMetrics 결과를 따른다."),
        "cost_note": "ListMetrics + GetMetricData 모두 과금.",
        "index_metadata_source": ("차원 수·거리 함수·백필 여부는 get_dynamodb_table_metrics(include_table_context=True).table_context.vector_index_metadata 에서 같은 DescribeTable 응답으로 제공된다(추가 호출 없음). 요청 수와 요청당 반환 결과 수는 어느 경로에도 없다."),
    }


@tool
def get_dynamodb_stream_metrics(table_name: str, period_minutes: int = 30) -> dict:
    """DynamoDB Streams GetRecords 지표를 Operation+StreamLabel+TableName 차원으로 조회합니다.

    ReturnedBytes / ReturnedRecordsCount 는 Streams GetRecords 전용 지표입니다.
    TableName 단독이나 TableName+Operation(GetItem/Query/Scan) 조합으로는 발행되지 않습니다.
    """
    invalid = _validate_target(table_name=table_name) or _validate_window(period_minutes)
    if invalid:
        return dict(invalid, table_name=table_name if isinstance(table_name, str) else None)
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]
    combos, discovery = _discover_combos(cw, "ReturnedRecordsCount", base,
                                         ["TableName", "Operation", "StreamLabel"])
    if not combos:
        failed = discovery.get("status") in {"error", "partial"}
        out = {
            "table_name": table_name,
            "status": "discovery_error" if failed else "unknown",
            "observation": _observation(start, end),
            "dimension_discovery": discovery,
            "note": (("ListMetrics 실패로 Operation+StreamLabel+TableName 조합을 확인하지 못했다 — "
                      "스트림 미활성이 아니라 미확인이다.") if failed else
                     ("ListMetrics 에 Operation+StreamLabel+TableName 조합이 없다 — "
                      "스트림 미활성 또는 GetRecords 트래픽 없음. 0 으로 단정하지 않는다.")),
            "cost_note": ("ListMetrics 요청 과금. 조합이 없을 때만 StreamSpecification 확인을 위해 "
                          "DescribeTable 1회가 추가된다(GetMetricData 는 호출하지 않는다)."),
        }
        if not failed:
            # 지표 미발행만으로는 '스트림 미설정' 과 '트래픽 없음' 을 구분할 수 없다.
            # DescribeTable 의 StreamSpecification 이 유일한 권위 근거다(읽기 전용 1회).
            context = _authoritative_read(_describe_table_context, table_name, include_ttl=False)
            known = context.get("describe_table_status") == "ok"
            evidence = {"source": "dynamodb DescribeTable (StreamSpecification)",
                        "describe_table_status": context.get("describe_table_status") or context.get("status"),
                        "stream_enabled": context.get("stream_enabled") if known else None,
                        "stream_view_type": context.get("stream_view_type") if known else None,
                        "latest_stream_label": context.get("latest_stream_label") if known else None,
                        "authoritative": bool(known)}
            if known and context.get("stream_enabled") is False:
                out["status"] = "not_applicable"
                out["note"] = ("DescribeTable 이 StreamEnabled=False 로 확인했다 — 스트림이 설정되지 "
                               "않았으므로 지표 결측이 정상이다(값 0 이 아니라 해당 없음).")
            elif known and context.get("stream_enabled") is True:
                out["note"] = ("스트림은 활성(StreamEnabled=True)인데 Operation+StreamLabel 조합이 "
                               "발행되지 않았다 — GetRecords 트래픽이 없었을 가능성이며 0 으로 "
                               "단정하지 않는다.")
            else:
                evidence["note"] = ("DescribeTable 로 StreamSpecification 을 확인하지 못했다 — "
                                    "미설정으로 단정하지 않고 unknown 을 유지한다.")
            out["stream_configuration_evidence"] = evidence
        return out
    queries = []
    for dims in combos:
        label = _dim_label(dims, "StreamLabel")
        operation = _dim_label(dims, "Operation")
        for name, (stats, _unit) in _STREAM_METRICS.items():
            for stat in stats:
                queries.append(((label, operation, name, stat), name, dims, stat))
    fetched = _fetch(cw, queries, start, end)
    streams = {}
    for dims in combos:
        label = _dim_label(dims, "StreamLabel")
        operation = _dim_label(dims, "Operation")
        # [FullScan3x B4-S22] StreamLabel 단독을 키로 쓰면 같은 라벨에 Operation 이 여럿일 때 첫 operation 만
        #   남고 나머지 값이 그 라벨 아래 덮어써져 라벨-값이 어긋난다. (label, operation) 복합 키로 분리.
        skey = f"{label}::{operation}"
        entry = streams.setdefault(skey, {"stream_label": label, "operation": operation, "metrics": {}})
        for name, (stats, unit) in _STREAM_METRICS.items():
            entry["metrics"][name] = {**_unit_fields(unit),
                                      "dimensions": ["Operation", "StreamLabel", "TableName"],
                                      "statistics": {stat: fetched[(label, operation, name, stat)]
                                                     for stat in stats}}
    return {"table_name": table_name, "period_minutes": period_minutes, "streams": streams,
            "status": _summary_status(streams, discovery),
            "observation": _observation(start, end), "dimension_discovery": discovery,
            "cost_note": "ListMetrics 요청 + GetMetricData 메트릭 수 기준 과금."}


@tool
def get_dynamodb_replication_metrics(table_name: str, period_minutes: int = 30) -> dict:
    """글로벌 테이블 복제 지표와 Kinesis 변경 데이터 캡처(위임 작업) 지표를 구분해 조회합니다.

    - TableName+ReceivingRegion: ReplicationLatency / PendingReplicationCount (글로벌 테이블)
    - TableName+DelegatedOperation: AgeOfOldestUnreplicatedRecord / ThrottledPutRecordCount /
      FailedToReplicateRecordCount / ConsumedChangeDataCaptureUnits (Kinesis Data Streams CDC)

    AgeOfOldestUnreplicatedRecord 는 글로벌 테이블이나 DynamoDB Streams 지표가 아니라
    Kinesis 데이터 스트림 복제 지연 지표입니다(공식 문서).
    """
    invalid = _validate_target(table_name=table_name) or _validate_window(period_minutes)
    if invalid:
        return dict(invalid, table_name=table_name if isinstance(table_name, str) else None)
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]
    out = {"table_name": table_name, "period_minutes": period_minutes,
           "observation": _observation(start, end),
           "global_table": {}, "kinesis_change_data_capture": {},
           "cost_note": "ListMetrics 요청 + GetMetricData 메트릭 수 기준 과금."}

    queries = []
    region_combos, region_discovery = _discover_combos(cw, "ReplicationLatency", base,
                                                       ["TableName", "ReceivingRegion"])
    for dims in region_combos:
        region = _dim_label(dims, "ReceivingRegion")
        for name, (stats, _unit) in _GLOBAL_TABLE_METRICS.items():
            for stat in stats:
                queries.append((("region", region, name, stat), name, dims, stat))

    delegated_combos, delegated_discovery = _discover_combos(
        cw, "AgeOfOldestUnreplicatedRecord", base, ["TableName", "DelegatedOperation"])
    out["dimension_discovery"] = {"ReplicationLatency": region_discovery,
                                  "AgeOfOldestUnreplicatedRecord": delegated_discovery}
    for dims in delegated_combos:
        delegated = _dim_label(dims, "DelegatedOperation")
        for name, (stats, _unit) in _DELEGATED_METRICS.items():
            for stat in stats:
                queries.append((("delegated", delegated, name, stat), name, dims, stat))

    if not queries:
        failed = [n for n, m in out["dimension_discovery"].items() if m.get("status") in {"error", "partial"}]
        out["status"] = "discovery_error" if failed else "unknown"
        out["note"] = (("ListMetrics 실패(%s)로 ReceivingRegion / DelegatedOperation 조합을 확인하지 "
                        "못했다 — 미구성이 아니라 미확인이다." % ", ".join(failed)) if failed else
                       ("ReceivingRegion / DelegatedOperation 차원 조합이 발행되지 않음 — "
                        "글로벌 테이블·Kinesis CDC 구성이 확인되지 않았다. 미구성이나 0으로 단정하지 않는다."))
        if not failed:
            # 두 축(글로벌 테이블 복제 / Kinesis CDC) 모두 권위 응답으로 미구성이 확인될 때만
            # not_applicable 이다. 한 축이라도 미확인이면 unknown 을 보존한다(0 대체 금지).
            context = _authoritative_read(_describe_table_context, table_name, include_ttl=False)
            kds = _authoritative_read(_describe_kinesis_destination, table_name)
            gt_known = context.get("describe_table_status") == "ok"
            kds_known = kds.get("status") == "ok"
            gt_absent = gt_known and not context.get("replica_regions")
            kds_absent = kds_known and kds.get("kinesis_destination_state") == "none_configured"
            out["configuration_evidence"] = {
                "global_table": {"source": "dynamodb DescribeTable (Replicas)",
                                 "describe_table_status": context.get("describe_table_status") or context.get("status"),
                                 "replica_regions": context.get("replica_regions") if gt_known else None,
                                 "configured": (bool(context.get("replica_regions")) if gt_known else None),
                                 "authoritative": bool(gt_known)},
                "kinesis_change_data_capture": {
                    "source": "dynamodb DescribeKinesisStreamingDestination",
                    "call_status": kds.get("status"),
                    "destination_state": kds.get("kinesis_destination_state"),
                    "destination_count": kds.get("destination_count") if kds_known else None,
                    "configured": ((kds.get("kinesis_destination_state") != "none_configured")
                                   if kds_known else None),
                    "authoritative": bool(kds_known)},
            }
            if gt_absent and kds_absent:
                out["status"] = "not_applicable"
                out["note"] = ("DescribeTable(Replicas 없음)과 DescribeKinesisStreamingDestination"
                               "(none_configured)이 두 축 모두 미구성을 확인했다 — 지표 결측이 "
                               "정상이다(값 0 이 아니라 해당 없음).")
            elif gt_known and kds_known:
                out["note"] = ("복제 또는 CDC 구성이 확인됐는데 차원 조합이 발행되지 않았다 — "
                               "트래픽이 없었을 가능성이며 0 으로 단정하지 않는다.")
            else:
                out["configuration_evidence"]["note"] = (
                    "권위 응답을 얻지 못한 축이 있어 미구성으로 단정하지 않고 unknown 을 유지한다.")
            out["cost_note"] = ("ListMetrics 요청 + GetMetricData 메트릭 수 기준 과금. 조합이 없을 "
                                "때만 DescribeTable 1회와 DescribeKinesisStreamingDestination 1회가 "
                                "추가된다.")
        return out

    fetched = _fetch(cw, queries, start, end)
    for dims in region_combos:
        region = _dim_label(dims, "ReceivingRegion")
        out["global_table"][region] = {
            name: {**_unit_fields(unit), "dimensions": ["TableName", "ReceivingRegion"],
                   "statistics": {stat: fetched[("region", region, name, stat)] for stat in stats}}
            for name, (stats, unit) in _GLOBAL_TABLE_METRICS.items()}
    for dims in delegated_combos:
        delegated = _dim_label(dims, "DelegatedOperation")
        out["kinesis_change_data_capture"][delegated] = {
            name: {**_unit_fields(unit), "dimensions": ["TableName", "DelegatedOperation"],
                   "statistics": {stat: fetched[("delegated", delegated, name, stat)] for stat in stats}}
            for name, (stats, unit) in _DELEGATED_METRICS.items()}
    out["status"] = _summary_status(out["global_table"], out["kinesis_change_data_capture"], out["dimension_discovery"])
    return out


_CI_RULE_PATTERN = re.compile(r"^DynamoDBContributorInsights-(?P<kind>PKC|PKT|SKC|SKT)-")
_CI_RULE_KINDS = {
    "PKC": "most accessed partition keys",
    "PKT": "most throttled partition keys",
    "SKC": "most accessed partition+sort keys",
    "SKT": "most throttled partition+sort keys",
}


# 공식 DescribeContributorInsights 응답의 ContributorInsightsMode 값(규칙명 추론보다 우선한다).
_CI_MODES = {
    "ACCESSED_AND_THROTTLED_KEYS": "accessed and throttled keys",
    "THROTTLED_KEYS": "throttled keys",
}
_CI_STATUSES = ("ENABLING", "ENABLED", "DISABLING", "DISABLED", "FAILED")


@tool
def get_dynamodb_contributor_insights(table_name: str, index_name: str = None) -> dict:
    """Contributor Insights 활성 상태/모드/규칙 목록을 읽기 전용으로 확인합니다.

    이 도구는 상태 조회만 수행하며 기능을 활성화하지 않습니다(활성화는 규칙 월정액 +
    처리 이벤트 기반 과금 발생). index_name 을 주면 그 GSI 의 규칙 상태를 확인합니다 —
    테이블과 GSI 는 각각 별도로 활성화되므로 테이블만 보고 'GSI 도 켜져 있다' 고 단정할 수 없습니다.
    모드는 공식 응답 필드 ContributorInsightsMode 를 1순위로 쓰고, 그 필드가 없는 경우에만
    규칙명(PKC/PKT/SKC/SKT) 파싱으로 보조 추론합니다. Top-N 기여자 보고서(GetInsightRuleReport)는
    기본 비활성 opt-in 스크립트 scripts/dynamodb-contributor-insights-report.py 로 분리되어 있습니다.
    """
    invalid = _validate_target(table_name=table_name, index_name=index_name)
    if invalid:
        return dict(invalid, table_name=table_name if isinstance(table_name, str) else None)
    ddb = _get_ddb_client()
    kwargs = {"TableName": table_name}
    if index_name:
        kwargs["IndexName"] = index_name
    try:
        resp = ddb.describe_contributor_insights(**kwargs)
        if not isinstance(resp, dict):
            raise ValueError("INVALID_CI_RESPONSE")
        if resp.get("TableName", table_name) != table_name or resp.get("IndexName", index_name) != index_name:
            raise ValueError("TARGET_MISMATCH")
        rules = resp.get("ContributorInsightsRuleList", [])
        if not isinstance(rules, list) or any(not isinstance(rule, str) or not 1 <= len(rule) <= 255 for rule in rules[:21]):
            raise ValueError("INVALID_CI_RULE_LIST")
        for field in ("ContributorInsightsMode", "ContributorInsightsStatus"):
            if resp.get(field) is not None and (not isinstance(resp[field], str) or len(resp[field]) > 128):
                raise ValueError("INVALID_CI_ENUM")
    except Exception as e:
        return {"table_name": table_name, "index_name": index_name, "status": "UNKNOWN",
                "error": type(e).__name__, "error_code": _aws_error_code(e),
                "observation": _point_in_time(),
                "note": ("DescribeContributorInsights 실패 — 비활성(DISABLED)으로 단정하지 않는다. "
                         "권한(dynamodb:DescribeContributorInsights) 또는 대상 존재를 확인해야 한다."),
                **_permission_state(e, ("dynamodb:DescribeContributorInsights",))}
    rules = resp.get("ContributorInsightsRuleList", [])[:20]
    rules_truncated = len(resp.get("ContributorInsightsRuleList", [])) > 20
    parsed = []
    for rule in rules:
        match = _CI_RULE_PATTERN.match(rule)
        parsed.append({"rule": rule,
                       "kind": _CI_RULE_KINDS.get(match.group("kind")) if match else "unknown",
                       "dynamodb_managed": bool(match)})
    kinds = {p["kind"] for p in parsed}
    official_mode = resp.get("ContributorInsightsMode")
    mode_source = "unavailable"
    mode = "unknown"
    if official_mode:
        # 공식 응답 필드가 있으면 규칙명 추론을 쓰지 않는다(추론은 규칙 명명 규약 변경에 취약하다).
        mode = _CI_MODES.get(official_mode, official_mode)
        mode_source = "ContributorInsightsMode"
    else:
        known_kinds = {k for k in kinds if k not in ("unknown", None)}
        if rules and known_kinds:
            # [FullScan3x B4-S21] 규칙은 있으나 룰명 파싱이 전부 실패한 경우를 'throttled keys' 로 단정하지 않는다.
            mode = ("throttled keys" if not any("accessed" in k for k in known_kinds)
                    else "accessed and throttled keys")
            mode_source = "rule_name_inference"
        elif rules:
            mode = "unknown_unparsed_rules"  # 규칙 존재하나 DynamoDB 관리형 규칙명 패턴과 불일치
            mode_source = "rule_name_inference_failed"
    status = resp.get("ContributorInsightsStatus") or "UNKNOWN"
    out = {
        "table_name": resp.get("TableName", table_name),
        "index_name": resp.get("IndexName", index_name),
        "scope": "gsi" if (resp.get("IndexName") or index_name) else "table",
        "status": status,
        "status_known": status in _CI_STATUSES,
        "mode": mode,
        "mode_official": official_mode,
        "rules_truncated": rules_truncated,
        "collection_status": "partial" if rules_truncated or status not in _CI_STATUSES else "ok",
        "mode_source": mode_source,
        "rule_list": rules,
        "rules": parsed,
        "observation": _point_in_time(),
        "report_tool": "scripts/dynamodb-contributor-insights-report.py (기본 비활성 opt-in, 읽기 전용)",
        "note": ("활성화/모드 변경은 과금에 직접 영향을 주므로 이 도구는 수행하지 않는다. "
                 "Top-N 보고서는 cloudwatch:GetInsightRuleReport 로 조회하며 요청 파라미터는 "
                 "Metrics(+OrderBy)다(Stats 라는 파라미터는 공식 API 에 없다). DynamoDB 생성 규칙에서 "
                 "의미 있는 값은 MaxContributorValue/Maximum 이며, 이 도구는 보고서를 호출하지 않는다."),
        "coverage_note": ("테이블과 각 GSI 는 개별적으로 활성화된다 — 이 결과는 요청한 대상 하나에만 "
                          "해당한다(index_name 생략 시 테이블 범위). 모드가 throttled keys 면 "
                          "'가장 많이 접근된 키'(핫키)는 수집되지 않는다."),
    }
    if resp.get("FailureException"):
        failure = resp["FailureException"]
        out["failure_exception"] = {"message_included": False,
                                    "ExceptionName": _safe_code(failure.get("ExceptionName")) if isinstance(failure, dict) else None}
        out["collection_status"] = "partial"
        out["note"] += " FailureException 이 있어 규칙이 정상 동작하지 않을 수 있다."
    if not out["status_known"]:
        out["status_note"] = ("공식 상태 집합(%s)에 없는 값이다 — 활성/비활성으로 단정하지 않는다."
                              % "/".join(_CI_STATUSES))
    return out


@tool
def get_dynamodb_sdk_evidence(table_name: str, evidence_file: str, period_minutes: int = 30) -> dict:
    """Read bounded owner-deployed DynamoDB SDK evidence, never issue data API calls.

    Requires DBOPS_DDB_SDK_EVIDENCE=enabled, private local
    DBOPS_DDB_SDK_EVIDENCE_DIR and DBOPS_DDB_SDK_TABLE_ARN matching table_name.
    evidence_file is a simple .jsonl basename, not an arbitrary path. SDK wrapper
    deployment belongs to the app owner. No raw item/key/query content is read out.
    """
    from tools.dynamodb_sdk_evidence import read_evidence
    return read_evidence(table_name, evidence_file, period_minutes)
