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
    "SuccessfulRequestLatency": (("Average", "p99"), "Milliseconds"),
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

_MAX_DIMENSION_COMBOS = 40
_MAX_QUERIES_PER_CALL = 500


def _get_cw_client():
    return boto3.client("cloudwatch", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


def _get_ddb_client():
    return boto3.client("dynamodb", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


def _period_for(metric_name):
    return 60 if metric_name in _ONE_MINUTE_METRICS else 300


def _window(period_minutes):
    end = datetime.now(timezone.utc)
    return end - timedelta(minutes=period_minutes), end


def _list_dimension_combos(cw, metric_name, dimension_filter, required_names):
    """ListMetrics 로 실제 발행 중인 차원 조합만 추린다(존재하지 않는 조합 조회 낭비 제거).

    required_names 와 이름 집합이 정확히 일치하는 조합만 반환한다 — CloudWatch 는
    차원 집합이 다르면 별개 메트릭이므로 부분 일치 조합을 섞으면 안 된다.
    """
    combos = []
    required = set(required_names)
    paginator = cw.get_paginator("list_metrics")
    for page in paginator.paginate(Namespace=NAMESPACE, MetricName=metric_name,
                                   Dimensions=dimension_filter):
        for metric in page.get("Metrics", []):
            dims = metric.get("Dimensions", [])
            if {d["Name"] for d in dims} != required:
                continue
            combos.append(sorted(dims, key=lambda d: d["Name"]))
            if len(combos) >= _MAX_DIMENSION_COMBOS:
                return combos
    return combos


def _aggregate(stat, values):
    if not values:
        return None
    if stat == "Sum":
        return sum(values)
    if stat in ("Maximum", "p99"):
        return max(values)
    if stat == "Minimum":
        return min(values)
    if stat == "SampleCount":
        return sum(values)
    return sum(values) / len(values)


def _fetch(cw, queries, start, end):
    """queries: [(key, metric_name, dimensions, stat[, namespace])] -> {key: result}

    GetMetricData 로 일괄 조회한다. 값이 없으면 0 이 아니라 no_data 로 구분한다.
    Sum 은 창(window) 전체 합, Average 는 데이터포인트 평균이며 집계 의미를 결과에 명시한다.
    """
    results = {}
    index = {}
    payload = []
    for i, query in enumerate(queries):
        key, metric_name, dims, stat = query[:4]
        namespace = query[4] if len(query) > 4 else NAMESPACE
        qid = "q%d" % i
        index[qid] = (key, metric_name, stat)
        payload.append({
            "Id": qid,
            "MetricStat": {
                "Metric": {"Namespace": namespace, "MetricName": metric_name, "Dimensions": dims},
                "Period": _period_for(metric_name),
                "Stat": stat,
            },
            "ReturnData": True,
        })

    for chunk_start in range(0, len(payload), _MAX_QUERIES_PER_CALL):
        chunk = payload[chunk_start:chunk_start + _MAX_QUERIES_PER_CALL]
        token = None
        while True:
            kwargs = {"MetricDataQueries": chunk, "StartTime": start, "EndTime": end,
                      "ScanBy": "TimestampAscending"}
            if token:
                kwargs["NextToken"] = token
            try:
                resp = cw.get_metric_data(**kwargs)
            except Exception as exc:  # 조회 실패를 0 으로 간주하지 않는다.
                for q in chunk:
                    key = index[q["Id"]][0]
                    results[key] = {"status": "error", "error": str(exc)}
                break
            for item in resp.get("MetricDataResults", []):
                key, metric_name, stat = index[item["Id"]]
                entry = results.setdefault(key, {"_values": [], "status": "ok"})
                if entry.get("status") == "error":
                    continue
                if item.get("StatusCode") == "InternalError":
                    results[key] = {"status": "error",
                                    "error": "; ".join(m.get("Value", "") for m in item.get("Messages", []))
                                             or "CloudWatch InternalError"}
                    continue
                entry["_values"].extend(item.get("Values", []))
            token = resp.get("NextToken")
            if not token:
                break

    final = {}
    for query in queries:
        key, metric_name, _dims, stat = query[:4]
        entry = results.get(key)
        if entry is None:
            final[key] = {"status": "no_data", "note": "조회 결과 없음(값 0 과 구분)"}
            continue
        if entry.get("status") == "error":
            final[key] = entry
            continue
        values = entry.get("_values", [])
        value = _aggregate(stat, values)
        if value is None:
            final[key] = {"status": "no_data", "statistic": stat,
                          "note": "해당 차원 조합에 데이터포인트 없음(0 이 아님)"}
            continue
        period = _period_for(metric_name)
        final[key] = {
            "status": "ok",
            "value": round(value, 4),
            "statistic": stat,
            "aggregation": "window_sum" if stat in ("Sum", "SampleCount") else
                           ("window_max" if stat in ("Maximum", "p99") else
                            ("window_min" if stat == "Minimum" else "datapoint_mean")),
            "period_seconds": period,
            "datapoints": len(values),
            "covered_seconds": len(values) * period,
        }
    return final


def _dim_label(dims, name):
    for d in dims:
        if d["Name"] == name:
            return d["Value"]
    return None


@tool
def list_dynamodb_tables() -> dict:
    """현재 리전의 DynamoDB 테이블 목록과 DescribeTable 메타데이터를 조회합니다.

    item_count / table_size_bytes 는 약 6시간 주기로 갱신되는 근사치입니다(공식 문서).
    """
    ddb = _get_ddb_client()
    tables = []
    try:
        paginator = ddb.get_paginator("list_tables")
        table_names = []
        for page in paginator.paginate():
            table_names.extend(page.get("TableNames", []))

        _CAP = 50  # [CWV-021] 조회 상한. 초과 시 truncated=True 로 명시(완전 목록으로 오인 방지).
        _truncated = len(table_names) > _CAP
        for name in table_names[:_CAP]:
            try:
                desc = ddb.describe_table(TableName=name)["Table"]
                tables.append({
                    "table_name": name,
                    "status": desc.get("TableStatus", ""),
                    "item_count": desc.get("ItemCount", 0),
                    "size_bytes": desc.get("TableSizeBytes", 0),
                    "size_mb": round(desc.get("TableSizeBytes", 0) / 1024 / 1024, 2),
                    "billing_mode": desc.get("BillingModeSummary", {}).get("BillingMode", "PROVISIONED"),
                    "read_capacity": desc.get("ProvisionedThroughput", {}).get("ReadCapacityUnits", 0),
                    "write_capacity": desc.get("ProvisionedThroughput", {}).get("WriteCapacityUnits", 0),
                    "gsi_count": len(desc.get("GlobalSecondaryIndexes", [])),
                    "lsi_count": len(desc.get("LocalSecondaryIndexes", [])),
                    "latest_stream_label": desc.get("LatestStreamLabel"),
                    "approximate_metadata": True,
                })
            except Exception:
                tables.append({"table_name": name, "error": "describe failed"})
    except Exception as e:
        return {"error": str(e)}

    return {"tables": tables, "count": len(tables),
            "total_discovered": len(table_names), "truncated": _truncated, "cap": _CAP,
            "note": ("item_count/size_bytes 는 약 6시간 지연 근사치이며 CloudWatch 시계열이 아니다."
                     + (f" ⚠️ 테이블이 {len(table_names)}개로 상한 {_CAP}개를 초과해 처음 {_CAP}개만 반환했다(truncated)." if _truncated else ""))}


@tool
def get_dynamodb_table_metrics(table_name: str, period_minutes: int = 30) -> dict:
    """DynamoDB 테이블의 CloudWatch 지표를 공식 차원 계약대로 조회합니다.

    TableName 단독 차원 지표(용량/스로틀/조건부쓰기/TTL)와 TableName+Operation 지표
    (ThrottledRequests/SystemErrors/ReturnedItemCount/SuccessfulRequestLatency)를 분리합니다.
    UserErrors 는 계정+리전 집계 지표이므로 여기서 조회하지 않습니다
    (get_dynamodb_account_metrics 사용). Streams 의 ReturnedBytes/ReturnedRecordsCount 는
    Operation+StreamLabel+TableName 지표이므로 get_dynamodb_stream_metrics 를 사용합니다.
    """
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]

    queries = [(name, name, base, stats[0]) for name, (stats, _unit) in _TABLE_METRICS.items()]
    operation_combos = {}
    for name, (stats, _unit) in _OPERATION_METRICS.items():
        combos = _list_dimension_combos(cw, name, base, ["TableName", "Operation"])
        operation_combos[name] = combos
        for dims in combos:
            op = _dim_label(dims, "Operation")
            for stat in stats:
                queries.append((("op", name, op, stat), name, dims, stat))

    source_combos = {}
    for name, (stats, _unit) in _SOURCE_METRICS.items():
        combos = _list_dimension_combos(cw, name, base, ["TableName", "Source"])
        source_combos[name] = combos
        for dims in combos:
            src = _dim_label(dims, "Source")
            for stat in stats:
                queries.append((("src", name, src, stat), name, dims, stat))

    fetched = _fetch(cw, queries, start, end)

    metrics = {}
    for name, (_stats, unit) in _TABLE_METRICS.items():
        entry = dict(fetched[name])
        entry["unit"] = unit
        entry["dimensions"] = ["TableName"]
        metrics[name] = entry

    for name, (stats, unit) in _OPERATION_METRICS.items():
        by_operation = {}
        for dims in operation_combos.get(name, []):
            op = _dim_label(dims, "Operation")
            per_stat = {}
            for stat in stats:
                per_stat[stat] = fetched[("op", name, op, stat)]
            by_operation[op] = per_stat
        entry = {"unit": unit, "dimensions": ["TableName", "Operation"], "by_operation": by_operation}
        if not by_operation:
            entry["status"] = "no_data"
            entry["note"] = "ListMetrics 에 TableName+Operation 조합이 없음(해당 Operation 트래픽 없음)"
        else:
            primary = stats[0]
            ok_values = [v[primary]["value"] for v in by_operation.values()
                         if v[primary].get("status") == "ok"]
            entry["status"] = "ok" if ok_values else "no_data"
            if ok_values:
                if primary == "Sum":
                    entry["total_sum"] = round(sum(ok_values), 4)
                    entry["aggregation"] = "operation_sum_of_window_sums"
                else:
                    entry["worst_operation_value"] = round(max(ok_values), 4)
                    entry["aggregation"] = "max_over_operations(per-operation %s)" % primary
                    entry["note"] = ("Operation 별 %s 를 합산하지 않는다 — 평균/백분위는 "
                                     "요청 수 가중이 필요하므로 최악 Operation 값만 제시한다." % primary)
        metrics[name] = entry

    for name, (stats, unit) in _SOURCE_METRICS.items():
        by_source = {}
        for dims in source_combos.get(name, []):
            src = _dim_label(dims, "Source")
            by_source[src] = {stat: fetched[("src", name, src, stat)] for stat in stats}
        entry = {"unit": unit, "dimensions": ["TableName", "Source"], "by_source": by_source,
                 "note": ("Source 차원은 고객 쓰기(Customer)와 글로벌 테이블 복제 유입 쓰기(GlobalTable)를 "
                          "분리한다. TableName 단독 값은 두 경로의 합이므로 Source 별 값과 더하면 이중 계상이다.")}
        if by_source:
            entry["status"] = "ok"
        else:
            entry["status"] = "not_applicable"
            entry["note"] += " 이 테이블에는 Source 조합이 발행되지 않는다(글로벌 테이블 미구성 추정) — 0 이 아니라 미적용."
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
        # [CWV-004] 한쪽(read 또는 write)만 ok 이면 결측 방향을 0 으로 더해 '완전한 total' 로
        #   오인하지 않는다. 관측된 방향만 합산하고 partial 여부/관측 방향/하한 여부를 함께 보고한다.
        _r_ok = read_throttle.get("status") == "ok"
        _w_ok = write_throttle.get("status") == "ok"
        _observed = [d for d, ok in (("read", _r_ok), ("write", _w_ok)) if ok]
        total = ((read_throttle.get("value", 0) or 0) if _r_ok else 0) + \
                ((write_throttle.get("value", 0) or 0) if _w_ok else 0)
        _partial = not (_r_ok and _w_ok)
        throttle = {
            "total_throttles": round(total, 4),
            "partial": _partial,
            "observed_directions": _observed,
            "lower_bound": _partial,
            "severity": "CRITICAL" if total > 100 else "WARNING" if total > 10 else "OK",
            "window_minutes": period_minutes,
            "causes": {name: metrics[name] for name in (
                "ReadProvisionedThroughputThrottleEvents", "WriteProvisionedThroughputThrottleEvents",
                "ReadKeyRangeThroughputThrottleEvents", "WriteKeyRangeThroughputThrottleEvents",
                "ReadMaxOnDemandThroughputThrottleEvents", "WriteMaxOnDemandThroughputThrottleEvents",
                "ReadAccountLimitThrottleEvents", "WriteAccountLimitThrottleEvents")},
            "note": ("원인별 스로틀(파티션/온디맨드 상한/프로비저닝/계정 한도)은 각기 다른 조치를 요구한다. "
                     "ThrottledRequests(요청 단위)와 Read/WriteThrottleEvents(이벤트 단위)는 서로 다른 지표다."),
        }
    metrics["ThrottleStatus"] = throttle

    capacity = {}
    for direction, consumed_key, provisioned_key, ondemand_key in (
        ("read", "ConsumedReadCapacityUnits", "ProvisionedReadCapacityUnits", "OnDemandMaxReadRequestUnits"),
        ("write", "ConsumedWriteCapacityUnits", "ProvisionedWriteCapacityUnits", "OnDemandMaxWriteRequestUnits"),
    ):
        consumed = metrics[consumed_key]
        provisioned = metrics[provisioned_key]
        if consumed.get("status") != "ok":
            capacity[direction] = {"status": consumed.get("status"), "note": "소비 용량 데이터 없음"}
            continue
        covered = consumed.get("covered_seconds") or 0
        if provisioned.get("status") == "ok" and provisioned.get("value", 0) > 0 and covered > 0:
            capacity[direction] = {
                "status": "ok",
                "utilization_percent": round(consumed["value"] * 100.0 / (provisioned["value"] * covered), 2),
                "consumed_units_window_sum": consumed["value"],
                "provisioned_units_per_second_avg": provisioned["value"],
                "covered_seconds": covered,
                "formula": "consumed_window_sum / (provisioned_avg_per_second * covered_seconds) * 100",
            }
        else:
            capacity[direction] = {
                "status": "not_applicable",
                "consumed_units_window_sum": consumed["value"],
                "covered_seconds": covered,
                "on_demand_max_request_units": metrics[ondemand_key],
                "note": ("Provisioned 용량 미발행 — 온디맨드 모드로 추정된다. 온디맨드에서는 "
                         "사용률 대신 OnDemandMax*RequestUnits 상한과 "
                         "*MaxOnDemandThroughputThrottleEvents 를 본다."),
            }
    metrics["CapacityUtilization"] = capacity

    return {
        "table_name": table_name,
        "period_minutes": period_minutes,
        "metrics": metrics,
        "excluded": {
            "UserErrors": "차원 없는 계정+리전 집계 지표 — get_dynamodb_account_metrics 사용",
            "ReturnedBytes": "Operation+StreamLabel+TableName(Streams) 지표 — get_dynamodb_stream_metrics 사용",
            "ReturnedRecordsCount": "Operation+StreamLabel+TableName(Streams) 지표 — get_dynamodb_stream_metrics 사용",
        },
        "aggregation_warning": ("FaultInjectionServiceInducedErrors 는 SystemErrors 의 부분집합이므로 "
                                "두 값을 더하면 이중 계상이다(공식 문서)."),
        "cost_note": "ListMetrics 요청 + GetMetricData(요청 메트릭 수 기준) 모두 과금된다. 온디맨드 조회도 무료가 아니다.",
    }


@tool
def get_dynamodb_account_metrics(period_minutes: int = 30) -> dict:
    """차원이 없는 DynamoDB 계정+리전 단위 지표를 조회합니다.

    UserErrors(HTTP 400 집계), AccountMaxReads/Writes, AccountMaxTableLevelReads/Writes,
    Account/MaxProvisionedTable 사용률이 대상입니다. 테이블 단위로 쪼갤 수 없는 지표이므로
    특정 테이블의 책임으로 해석하면 안 됩니다.
    """
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    queries = [((name, stat), name, [], stat)
               for name, (stats, _unit) in _ACCOUNT_METRICS.items() for stat in stats]
    fetched = _fetch(cw, queries, start, end)
    metrics = {}
    for name, (stats, unit) in _ACCOUNT_METRICS.items():
        metrics[name] = {"unit": unit, "dimensions": [],
                         "statistics": {stat: fetched[(name, stat)] for stat in stats}}
    return {
        "scope": "account+region",
        "region": os.getenv("AWS_REGION", "ap-northeast-2"),
        "period_minutes": period_minutes,
        "metrics": metrics,
        "note": ("UserErrors 는 ProvisionedThroughputExceededException(ThrottledRequests)과 "
                 "ConditionalCheckFailedException(ConditionalCheckFailedRequests)을 제외한 "
                 "HTTP 400 집계이며, 테이블/Operation 차원으로 발행되지 않는다."),
        "usage_metrics_note": ("공식 'Usage metrics' 절의 AccountProvisionedRead/WriteCapacityUnits, TableCount 는 "
                               "이 도구에서 조회하지 않는다 — 해당 절이 네임스페이스와 차원을 명시하지 않아 임의 배선이 "
                               "불가하다. 네임스페이스를 응답에서 해석하는 별도 opt-in 도구 "
                               "get_dynamodb_usage_quota_metrics 를 사용한다."),
        "cost_note": "GetMetricData 요청 메트릭 수 기준 과금(온디맨드 조회도 과금).",
    }


@tool
def get_dynamodb_gsi_metrics(table_name: str, index_name: str, period_minutes: int = 30) -> dict:
    """GSI(Global Secondary Index) 지표를 TableName+GlobalSecondaryIndexName 차원으로 조회합니다.

    GSI 는 테이블과 별도의 처리량을 가지며 독립적으로 스로틀됩니다. TableName 단독 차원 값에는
    GSI 소비량이 포함되지 않으므로(공식 문서) 테이블 지표와 합산해 해석하면 안 됩니다.
    """
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    dims = [{"Name": "GlobalSecondaryIndexName", "Value": index_name},
            {"Name": "TableName", "Value": table_name}]
    queries = [(name, name, dims, stats[0]) for name, (stats, _unit) in _GSI_METRICS.items()]
    source_combos = {}
    for name, (stats, _unit) in _SOURCE_METRICS.items():
        combos = _list_dimension_combos(cw, name, dims,
                                        ["TableName", "GlobalSecondaryIndexName", "Source"])
        source_combos[name] = combos
        for combo in combos:
            src = _dim_label(combo, "Source")
            for stat in stats:
                queries.append((("src", name, src, stat), name, combo, stat))
    fetched = _fetch(cw, queries, start, end)
    metrics = {}
    for name, (_stats, unit) in _GSI_METRICS.items():
        entry = dict(fetched[name])
        entry["unit"] = unit
        entry["dimensions"] = ["TableName", "GlobalSecondaryIndexName"]
        metrics[name] = entry
    for name, (stats, unit) in _SOURCE_METRICS.items():
        by_source = {}
        for combo in source_combos.get(name, []):
            src = _dim_label(combo, "Source")
            by_source[src] = {stat: fetched[("src", name, src, stat)] for stat in stats}
        entry = {"unit": unit, "dimensions": ["TableName", "GlobalSecondaryIndexName", "Source"],
                 "by_source": by_source,
                 "note": "GSI 쓰기 소비를 고객 쓰기와 글로벌 테이블 복제 유입 쓰기로 분리한다."}
        if by_source:
            entry["status"] = "ok"
        else:
            entry["status"] = "not_applicable"
            entry["note"] += " 이 GSI 에는 Source 조합이 발행되지 않는다 — 0 이 아니라 미적용."
        metrics[name + "_by_source"] = entry
    return {
        "table_name": table_name,
        "index_name": index_name,
        "period_minutes": period_minutes,
        "metrics": metrics,
        "excluded": dict(_ALWAYS_ZERO_NOTE),
        "note": "WriteAccountLimitThrottleEvents 는 공식 문서상 TableName 차원만 발행되어 GSI 조회 대상에서 제외한다.",
        "cost_note": "GetMetricData 요청 메트릭 수 기준 과금.",
    }


_USAGE_METRIC_NAMES = tuple(_ACCOUNT_USAGE_METRICS)
_USAGE_ENABLE_ENV = "DBOPS_DDB_USAGE_METRICS"


def _get_service_quotas_client():
    return boto3.client("service-quotas", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))


def _resolve_usage_metric_sources(quotas_client):
    """ServiceQuotas ListServiceQuotas 응답의 UsageMetric 에서 네임스페이스·차원·권장 통계를 얻는다.

    공식 MetricInfo 구조: MetricNamespace / MetricName / MetricDimensions / MetricStatisticRecommendation.
    네임스페이스를 코드에 하드코딩하지 않기 위한 유일한 공식 경로다.
    """
    resolved = []
    paginator = quotas_client.get_paginator("list_service_quotas")
    for page in paginator.paginate(ServiceCode="dynamodb"):
        for quota in page.get("Quotas", []):
            info = quota.get("UsageMetric") or {}
            name = info.get("MetricName")
            namespace = info.get("MetricNamespace")
            if not name or not namespace:
                continue
            resolved.append({
                "quota_name": quota.get("QuotaName"),
                "quota_code": quota.get("QuotaCode"),
                "namespace": namespace,
                "metric_name": name,
                "dimensions": [{"Name": k, "Value": v}
                               for k, v in sorted((info.get("MetricDimensions") or {}).items())],
                "recommended_statistic": info.get("MetricStatisticRecommendation") or "Maximum",
            })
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
    둘 다에서 확인되지 않으면 not_applicable 로 반환하고 0 으로 단정하지 않습니다.
    """
    if os.getenv(_USAGE_ENABLE_ENV, "").strip().lower() != "enabled":
        return {
            "status": "disabled",
            "reason": "기본 비활성 opt-in. %s=enabled 로 명시 활성화해야 실행된다." % _USAGE_ENABLE_ENV,
            "why": ("ServiceQuotas ListServiceQuotas 와 CloudWatch ListMetrics 를 추가로 호출하므로 "
                    "상시 실행 시 API 요청 과금이 늘어난다. 네임스페이스가 공식 문서에 명시되지 않은 상태라 "
                    "기본 배선 대상이 아니다."),
        }
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    resolved, resolve_error = [], None
    try:
        resolved = _resolve_usage_metric_sources(_get_service_quotas_client())
    except Exception as exc:  # 권한/엔드포인트 문제를 결측으로 숨기지 않는다.
        resolve_error = "%s: %s" % (type(exc).__name__, exc)

    queries, planned = [], []
    for item in resolved:
        key = ("sq", item["namespace"], item["metric_name"], item["recommended_statistic"])
        queries.append((key, item["metric_name"], item["dimensions"],
                        item["recommended_statistic"], item["namespace"]))
        planned.append(dict(item, source="service_quotas_usage_metric", key=list(key)))

    listmetrics_hits = {}
    for name in _USAGE_METRIC_NAMES:
        stats, _unit = _ACCOUNT_USAGE_METRICS[name]
        combos = []
        _combo_truncated = False  # [CWV-005] 안쪽 break 가 page 루프만 끊어 40 cap 을 초과하던 문제 수정.
        try:
            paginator = cw.get_paginator("list_metrics")
            for page in paginator.paginate(Namespace=NAMESPACE, MetricName=name):
                for metric in page.get("Metrics", []):
                    if len(combos) >= _MAX_DIMENSION_COMBOS:
                        _combo_truncated = True
                        break
                    combos.append(sorted(metric.get("Dimensions", []), key=lambda d: d["Name"]))
                if _combo_truncated:
                    break  # 바깥 pagination 루프까지 탈출 (cap 엄격 적용)
        except Exception as exc:
            listmetrics_hits[name] = {"status": "error", "error": "%s: %s" % (type(exc).__name__, exc)}
            continue
        listmetrics_hits[name] = {"status": "ok" if combos else "not_published",
                                  "truncated": _combo_truncated, "cap": _MAX_DIMENSION_COMBOS,
                                  "dimension_sets": [[d["Name"] for d in c] for c in combos]}
        for combo in combos:
            key = ("lm", NAMESPACE, name, tuple(d["Value"] for d in combo), stats[0])
            queries.append((key, name, combo, stats[0], NAMESPACE))
            planned.append({"source": "cloudwatch_list_metrics", "namespace": NAMESPACE,
                            "metric_name": name, "dimensions": combo,
                            "recommended_statistic": stats[0], "key": [str(part) for part in key]})

    if not queries:
        return {
            "status": "not_applicable",
            "region": os.getenv("AWS_REGION", "ap-northeast-2"),
            "resolved_usage_metrics": resolved,
            "service_quotas_error": resolve_error,
            "cloudwatch_list_metrics": listmetrics_hits,
            "note": ("ServiceQuotas UsageMetric 과 CloudWatch ListMetrics 어디에서도 사용량 지표를 확인하지 "
                     "못했다. 공식 'Usage metrics' 절이 네임스페이스/차원을 명시하지 않으므로 임의 네임스페이스로 "
                     "쿼리하지 않는다 — 미확인이며 0 이 아니다."),
            "cost_note": "ListServiceQuotas + ListMetrics 호출만 발생했다.",
        }

    fetched = _fetch(cw, queries, start, end)
    values = []
    for item in planned:
        key = item["key"]
        lookup = tuple(key) if not isinstance(key, list) else None
        values.append(item)
    results = []
    for query, item in zip(queries, planned):
        results.append({"source": item["source"], "namespace": item["namespace"],
                        "metric_name": item["metric_name"],
                        "dimensions": [d["Name"] for d in query[2]],
                        "statistic": query[3], "result": fetched[query[0]]})
    return {
        "status": "ok",
        "region": os.getenv("AWS_REGION", "ap-northeast-2"),
        "resolved_usage_metrics": resolved,
        "service_quotas_error": resolve_error,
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
    ListMetrics 로 확인된 조합만 조회하고, 없으면 not_applicable 로 반환합니다(0 이 아님).
    """
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]
    combos_by_metric = {}
    queries = []
    for name, (stats, _unit) in _VECTOR_METRICS.items():
        combos = _list_dimension_combos(cw, name, base, ["TableName", "VectorIndexName"])
        combos_by_metric[name] = combos
        for combo in combos:
            index_name = _dim_label(combo, "VectorIndexName")
            for stat in stats:
                queries.append(((name, index_name, stat), name, combo, stat))
    if not queries:
        return {
            "table_name": table_name,
            "period_minutes": period_minutes,
            "status": "not_applicable",
            "note": ("이 테이블에는 TableName+VectorIndexName 조합이 발행되지 않는다(벡터 인덱스 미사용 추정). "
                     "0 이 아니라 미적용이다."),
            "cost_note": "ListMetrics 요청만 과금됐다(GetMetricData 미호출).",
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
        "status": "ok",
        "by_vector_index": by_index,
        "note": ("공식 문서의 'List of Available Dimensions' 표에는 VectorIndexName 이 열거되어 있지 않지만 "
                 "두 지표의 Dimensions 항목에는 TableName, VectorIndexName 으로 명시되어 있다 — 문서 내 불일치이므로 "
                 "실제 발행 조합은 ListMetrics 결과를 따른다."),
        "cost_note": "ListMetrics + GetMetricData 모두 과금.",
    }


@tool
def get_dynamodb_stream_metrics(table_name: str, period_minutes: int = 30) -> dict:
    """DynamoDB Streams GetRecords 지표를 Operation+StreamLabel+TableName 차원으로 조회합니다.

    ReturnedBytes / ReturnedRecordsCount 는 Streams GetRecords 전용 지표입니다.
    TableName 단독이나 TableName+Operation(GetItem/Query/Scan) 조합으로는 발행되지 않습니다.
    """
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]
    combos = _list_dimension_combos(cw, "ReturnedRecordsCount", base,
                                    ["TableName", "Operation", "StreamLabel"])
    if not combos:
        return {
            "table_name": table_name,
            "status": "not_applicable",
            "note": ("ListMetrics 에 Operation+StreamLabel+TableName 조합이 없다 — "
                     "스트림 미활성 또는 GetRecords 트래픽 없음. 0 으로 단정하지 않는다."),
            "cost_note": "ListMetrics 요청 과금.",
        }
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
            entry["metrics"][name] = {"unit": unit,
                                      "dimensions": ["Operation", "StreamLabel", "TableName"],
                                      "statistics": {stat: fetched[(label, operation, name, stat)]
                                                     for stat in stats}}
    return {"table_name": table_name, "period_minutes": period_minutes, "streams": streams,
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
    cw = _get_cw_client()
    start, end = _window(period_minutes)
    base = [{"Name": "TableName", "Value": table_name}]
    out = {"table_name": table_name, "period_minutes": period_minutes,
           "global_table": {}, "kinesis_change_data_capture": {},
           "cost_note": "ListMetrics 요청 + GetMetricData 메트릭 수 기준 과금."}

    queries = []
    region_combos = _list_dimension_combos(cw, "ReplicationLatency", base,
                                           ["TableName", "ReceivingRegion"])
    for dims in region_combos:
        region = _dim_label(dims, "ReceivingRegion")
        for name, (stats, _unit) in _GLOBAL_TABLE_METRICS.items():
            for stat in stats:
                queries.append((("region", region, name, stat), name, dims, stat))

    delegated_combos = _list_dimension_combos(cw, "AgeOfOldestUnreplicatedRecord", base,
                                              ["TableName", "DelegatedOperation"])
    for dims in delegated_combos:
        delegated = _dim_label(dims, "DelegatedOperation")
        for name, (stats, _unit) in _DELEGATED_METRICS.items():
            for stat in stats:
                queries.append((("delegated", delegated, name, stat), name, dims, stat))

    if not queries:
        out["status"] = "not_applicable"
        out["note"] = ("ReceivingRegion / DelegatedOperation 차원 조합이 발행되지 않음 — "
                       "글로벌 테이블·Kinesis CDC 미구성. 0 으로 단정하지 않는다.")
        return out

    fetched = _fetch(cw, queries, start, end)
    for dims in region_combos:
        region = _dim_label(dims, "ReceivingRegion")
        out["global_table"][region] = {
            name: {"unit": unit, "dimensions": ["TableName", "ReceivingRegion"],
                   "statistics": {stat: fetched[("region", region, name, stat)] for stat in stats}}
            for name, (stats, unit) in _GLOBAL_TABLE_METRICS.items()}
    for dims in delegated_combos:
        delegated = _dim_label(dims, "DelegatedOperation")
        out["kinesis_change_data_capture"][delegated] = {
            name: {"unit": unit, "dimensions": ["TableName", "DelegatedOperation"],
                   "statistics": {stat: fetched[("delegated", delegated, name, stat)] for stat in stats}}
            for name, (stats, unit) in _DELEGATED_METRICS.items()}
    return out


_CI_RULE_PATTERN = re.compile(r"^DynamoDBContributorInsights-(?P<kind>PKC|PKT|SKC|SKT)-")
_CI_RULE_KINDS = {
    "PKC": "most accessed partition keys",
    "PKT": "most throttled partition keys",
    "SKC": "most accessed partition+sort keys",
    "SKT": "most throttled partition+sort keys",
}


@tool
def get_dynamodb_contributor_insights(table_name: str) -> dict:
    """Contributor Insights 활성 상태와 생성된 규칙 목록을 읽기 전용으로 확인합니다.

    이 도구는 상태 조회만 수행하며 기능을 활성화하지 않습니다(활성화는 규칙 월정액 +
    처리 이벤트 기반 과금 발생). Top-N 기여자 보고서(GetInsightRuleReport)는 기본 비활성
    opt-in 스크립트 scripts/dynamodb-contributor-insights-report.py 로 분리되어 있습니다.
    """
    ddb = _get_ddb_client()
    try:
        resp = ddb.describe_contributor_insights(TableName=table_name)
    except Exception as e:
        return {"table_name": table_name, "status": "UNKNOWN", "error": str(e)}
    rules = resp.get("ContributorInsightsRuleList", [])
    parsed = []
    for rule in rules:
        match = _CI_RULE_PATTERN.match(rule)
        parsed.append({"rule": rule,
                       "kind": _CI_RULE_KINDS.get(match.group("kind")) if match else "unknown",
                       "dynamodb_managed": bool(match)})
    kinds = {p["kind"] for p in parsed}
    mode = "unknown"
    # [FullScan3x B4-S21] 규칙은 있으나 룰명 파싱이 전부 실패(kind=unknown)한 경우를 'throttled keys' 로
    #   단정하지 않는다. 파싱된(관리형) kind 가 하나라도 있을 때만 모드를 판정한다.
    known_kinds = {k for k in kinds if k not in ("unknown", None)}
    if rules and known_kinds:
        mode = ("throttled keys" if not any("accessed" in k for k in known_kinds)
                else "accessed and throttled keys")
    elif rules:
        mode = "unknown_unparsed_rules"  # 규칙 존재하나 DynamoDB 관리형 규칙명 패턴과 불일치
    return {
        "table_name": table_name,
        "status": resp.get("ContributorInsightsStatus", "DISABLED"),
        "mode": mode,
        "rule_list": rules,
        "rules": parsed,
        "report_tool": "scripts/dynamodb-contributor-insights-report.py (기본 비활성 opt-in, 읽기 전용)",
        "note": ("활성화/모드 변경은 과금에 직접 영향을 주므로 이 도구는 수행하지 않는다. "
                 "Top-N 보고서는 cloudwatch:GetInsightRuleReport 로 조회하며 요청 파라미터는 "
                 "Metrics(+OrderBy)다(Stats 라는 파라미터는 공식 API 에 없다). DynamoDB 생성 규칙에서 "
                 "의미 있는 값은 MaxContributorValue/Maximum 이며, 이 도구는 보고서를 호출하지 않는다."),
    }
