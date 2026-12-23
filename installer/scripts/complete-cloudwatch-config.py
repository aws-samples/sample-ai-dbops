#!/usr/bin/env python3
"""Offline YACE v0.55 configuration completion, no AWS or database calls.

Partition DynamoDB metrics by exact dimension set. Account metrics use a static
job without dimensions, not a table discovery job. ElastiCache node metrics need
both CacheClusterId and CacheNodeId. Does not turn CloudWatch on when disabled.
"""
import argparse
import copy
from pathlib import Path
import yaml

TABLE = {
    "ConsumedReadCapacityUnits": ["Sum", "Average", "Maximum"],
    "ConsumedWriteCapacityUnits": ["Sum", "Average", "Maximum"],
    "ProvisionedReadCapacityUnits": ["Average"],
    "ProvisionedWriteCapacityUnits": ["Average"],
    "ReadThrottleEvents": ["Sum"], "WriteThrottleEvents": ["Sum"],
    "ConditionalCheckFailedRequests": ["Sum"], "TransactionConflict": ["Sum"],
    "TimeToLiveDeletedItemCount": ["Sum"],
    "ReadAccountLimitThrottleEvents": ["Sum"],
    "WriteAccountLimitThrottleEvents": ["Sum"],
}
CAUSE = {direction + reason + "ThrottleEvents": ["Sum"]
         for direction in ("Read", "Write")
         for reason in ("KeyRangeThroughput", "MaxOnDemandThroughput", "ProvisionedThroughput")}
OPERATION = {"ThrottledRequests": ["Sum"], "SystemErrors": ["Sum"],
             "FaultInjectionServiceInducedErrors": ["Sum"],
             "SuccessfulRequestLatency": ["Average", "p99", "SampleCount"],
             "ReturnedItemCount": ["Sum"]}
# FIS errors are a subset of SystemErrors, not an additive independent total.
VECTOR = {"VectorSearchRequestBytes": ["Sum"], "VectorWriteRequestBytes": ["Sum"]}
GSI = {k: v for k, v in TABLE.items() if k in (
    "ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits", "ProvisionedReadCapacityUnits",
    "ProvisionedWriteCapacityUnits", "ReadThrottleEvents", "WriteThrottleEvents")}
GSI["ReadAccountLimitThrottleEvents"] = ["Sum"]
ON_DEMAND = {"OnDemandMaxReadRequestUnits": ["Maximum"],
             "OnDemandMaxWriteRequestUnits": ["Maximum"]}
SOURCE = {"ConsumedWriteCapacityUnits": ["Sum"]}
GSI.update({"OnlineIndexPercentageProgress": ["Maximum"]})
# AWS explicitly documents the other OnlineIndex* counters as expected zero on current builds.
ACCOUNT = {"AccountMaxReads": ["Maximum"], "AccountMaxWrites": ["Maximum"],
           "UserErrors": ["Sum"], "AccountMaxTableLevelReads": ["Maximum"],
           "AccountMaxTableLevelWrites": ["Maximum"],
           "AccountProvisionedReadCapacityUtilization": ["Average"],
           "AccountProvisionedWriteCapacityUtilization": ["Average"],
           "MaxProvisionedTableReadCapacityUtilization": ["Average", "Maximum"],
           "MaxProvisionedTableWriteCapacityUtilization": ["Average", "Maximum"]}
STREAM = {"ReturnedRecordsCount": ["Sum"], "ReturnedBytes": ["Sum"],
          "SuccessfulRequestLatency": ["Average", "p99", "SampleCount"]}
REPLICATION = {"ReplicationLatency": ["Average", "Maximum"], "PendingReplicationCount": ["Average"]}
KINESIS = {"AgeOfOldestUnreplicatedRecord": ["Maximum"],
           "ThrottledPutRecordCount": ["SampleCount", "Maximum"],
           "FailedToReplicateRecordCount": ["Sum"], "ConsumedChangeDataCaptureUnits": ["Average"]}


# AWS DynamoDB metrics-dimensions: all metrics not explicitly listed as
# one-minute counters are published on five-minute intervals. This includes
# provisioned/on-demand limit gauges and global-table replication.
SPARSE_FIVE_MINUTE = set(ACCOUNT) - {"UserErrors"} | set(ON_DEMAND) | set(REPLICATION) | set(KINESIS) | set(VECTOR) | {
    "ProvisionedReadCapacityUnits", "ProvisionedWriteCapacityUnits",
    "OnlineIndexPercentageProgress", "PendingReplicationCount",
}


def metric_specs(metrics, interval):
    # YACE v0.55 selects the latest datapoint (rather than summing the window).
    # A 60-second Sum scraped every 300 seconds silently loses up to 4 buckets.
    # Align the end of each metrics query to the period grid. Without alignment,
    # overlapping moving 300s buckets can repeat or skip a slice of Sum traffic.
    # Sparse 5-minute-published metrics need at least a 5-minute period even if
    # the user scrapes more often; that cannot manufacture 1-minute datapoints.
    def period_for(name):
        if name in SPARSE_FIVE_MINUTE:
            return max(300, ((interval + 299) // 300) * 300)
        return max(60, ((interval + 59) // 60) * 60)
    return [{"name": name, "statistics": list(stats), "period": period_for(name),
             "length": max(900, 2 * period_for(name) + 600), "delay": 120,
             "nilToZero": False}
            for name, stats in metrics.items()]


def _align_period(interval):
    # [COL-01] RDS/ElastiCache 디스커버리 job 의 period 를 scrape interval 에 정렬한다.
    #   YACE v0.55 는 쿼리 창의 최신 한 버킷만 노출하므로, period 가 scrape 보다 짧으면
    #   (예: period=60, scrape=300) 관측 창에 빈 구간이 생겨 5분 중 1분치만 보인다.
    #   length 만 늘리는 것으로는 해결되지 않는다 — period 자체를 올려야 한다.
    #   RDS/EC 지표는 1분 published 이므로 60초 그리드로 올림(최소 60). interval=300 → period=300.
    return max(60, ((interval + 59) // 60) * 60)


def _align_length(period):
    return max(900, 2 * period + 600)


def complete(config, region, mode="exclusive", enabled=False, interval=300, elasticache_tiering=False):
    if mode not in {"native", "exclusive", "full", "essential", "off"}:
        raise ValueError("unsupported CloudWatch mode")
    if not 60 <= interval <= 3600:
        raise ValueError("CloudWatch interval must be 60..3600 seconds")
    if not region or not isinstance(region, str):
        raise ValueError("region is required")
    out = copy.deepcopy(config)
    out["apiVersion"] = "v1alpha1"
    jobs = out.setdefault("discovery", {}).get("jobs") or []
    jobs = [j for j in jobs if j.get("type") not in ("AWS/DynamoDB", "dynamodb")]
    jobs = [j for j in jobs if not (j.get("type") in ("AWS/ElastiCache", "ec")
            and "Tier" in j.get("dimensionNameRequirements", []))]
    tier_jobs = []
    for job in jobs:
        # [COL-01] RDS 디스커버리 job: period 를 scrape interval 에 정렬(기존 인라인 period:60 교체).
        if job.get("type") in ("AWS/RDS", "rds"):
            _p = _align_period(interval)
            for metric in job.get("metrics", []):
                metric["period"] = _p
                metric["length"] = _align_length(_p)
                metric["delay"] = 120
                metric.setdefault("nilToZero", False)
        if job.get("type") in ("AWS/ElastiCache", "ec"):
            job["dimensionNameRequirements"] = ["CacheClusterId", "CacheNodeId"]
            # [COL-01] period 를 scrape interval 에 정렬(기존 하드코딩 60 교체).
            _p = _align_period(interval)
            for metric in job.get("metrics", []):
                metric["period"] = _p
                metric["length"] = _align_length(_p)
                metric["nilToZero"] = False
                if metric["name"] in ("SuccessfulReadRequestLatency", "SuccessfulWriteRequestLatency"):
                    metric["statistics"] = ["Average", "Maximum", "SampleCount", "p50", "p99"]
                elif any(str(stat).startswith("p") for stat in metric.get("statistics", [])):
                    raise ValueError("ElastiCache INFO gauges must not use request percentiles")
            if elasticache_tiering and mode != "off":
                tier = copy.deepcopy(job)
                tier["dimensionNameRequirements"] = ["CacheClusterId", "CacheNodeId", "Tier"]
                tier["metrics"] = metric_specs({"BytesUsedForCache": ["Average", "Maximum"],
                                                "CurrItems": ["Average", "Maximum"]}, interval)
                tier_jobs.append(tier)
    jobs.extend(tier_jobs)
    out["discovery"]["jobs"] = jobs
    static = [j for j in (out.get("static") or []) if not j.get("name", "").startswith("dbops-ddb-")]
    if enabled and mode != "off":
        table = dict(TABLE)
        if mode == "essential":
            table = {k: v for k, v in table.items() if k in (
                "ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits", "ReadThrottleEvents", "WriteThrottleEvents")}
            operation = {k: v for k, v in OPERATION.items() if k in ("SystemErrors", "FaultInjectionServiceInducedErrors", "ThrottledRequests")}
            account = {"UserErrors": ["Sum"]}
        else:
            table.update(CAUSE)
            table.update(ON_DEMAND)
            operation, account = OPERATION, ACCOUNT
        groups = [( ["TableName"], table ), ( ["TableName", "Operation"], operation )]
        if mode != "essential":
            groups.extend([
                (["TableName", "GlobalSecondaryIndexName"], dict(GSI, **CAUSE, **ON_DEMAND)),
                (["TableName", "Source"], SOURCE),
                (["TableName", "GlobalSecondaryIndexName", "Source"], SOURCE),
                (["TableName", "Operation", "StreamLabel"], STREAM),
                (["TableName", "ReceivingRegion"], REPLICATION),
                (["TableName", "DelegatedOperation"], KINESIS),
                (["TableName", "VectorIndexName"], VECTOR),
            ])
        for dimensions, metrics in groups:
            # [G03-fix] period 는 interval 과 일치시킨다(테스트 계약: period>=interval, 기본 300).
            #   period 를 60 으로 고정하면 300/600초 scrape 에서 중간 버킷을 잃고 테스트가 깨진다.
            #   초당 환산이 필요한 소비율은 recording rule 에서 Sum/60 대신 CloudWatch Average 통계를
            #   사용해 period 에 독립적으로 계산한다(아래 recording-rules.yaml 참조).
            jobs.append({"type": "AWS/DynamoDB", "regions": [region],
                         "dimensionNameRequirements": dimensions,
                         "metrics": metric_specs(metrics, interval)})
        static.append({"name": "dbops-ddb-account-region", "namespace": "AWS/DynamoDB",
                       "regions": [region], "dimensions": [], "metrics": metric_specs(account, interval)})
    if static:
        out["static"] = static
    else:
        out.pop("static", None)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--configmap", type=Path, required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--mode", required=True)
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--dynamodb", choices=("true", "false"), required=True)
    ap.add_argument("--elasticache-tiering", choices=("true", "false"), default="false")
    a = ap.parse_args()
    cm = yaml.safe_load(a.configmap.read_text(encoding="utf-8"))
    config = yaml.safe_load(cm["data"]["config.yml"]) or {}
    config = complete(config, a.region, a.mode, a.dynamodb == "true", a.interval, a.elasticache_tiering == "true")
    cm["data"]["config.yml"] = yaml.safe_dump(config, sort_keys=False)
    # Amazon Linux 2023's default Python 3.9 has no Path.write_text(newline=).
    with a.configmap.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(yaml.safe_dump(cm, sort_keys=False))


if __name__ == "__main__":
    main()
