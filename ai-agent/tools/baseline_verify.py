"""
Before/After 검증 도구

모든 Action에 대해 사전(Baseline)/사후(After) 메트릭을 비교하여
개선 여부를 판단합니다.

워크플로우:
1. capture_baseline() → Action 실행 전 주요 메트릭 캡처
2. (Agent가 Action 수행)
3. verify_improvement() → 대기 후 재측정 및 비교
4. format_comparison() → 개선율 계산 및 판정
"""

import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import os
import boto3
import yaml
from strands import tool


def _load_config() -> dict:
    """설정 파일을 로드합니다."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "db_config.yaml"), "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _cw_dimension(db_identifier: str) -> str:
    """AWS/RDS 지표의 차원 이름: 식별자가 DB 클러스터면 DBClusterIdentifier, 아니면 DBInstanceIdentifier."""
    try:
        boto3.client("rds", region_name=os.getenv("AWS_REGION", "ap-northeast-2")).describe_db_clusters(
            DBClusterIdentifier=db_identifier)
        return "DBClusterIdentifier"
    except Exception:
        return "DBInstanceIdentifier"


def _get_current_metrics(db_identifier: str, dbi_resource_id: str | None = None) -> dict:
    """
    현재 주요 메트릭을 수집합니다.

    CloudWatch에서 CPU, DB Load, Latency를 조회하고
    pg_stat_statements에서 Top SQL 통계를 수집합니다.

    Args:
        db_identifier: Aurora 클러스터 식별자

    Returns:
        현재 메트릭 스냅샷
    """
    cw_client = boto3.client("cloudwatch", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))
    pi_client = boto3.client("pi", region_name=os.getenv("AWS_REGION", "ap-northeast-2"))
    # Aurora 클러스터는 DBClusterIdentifier, 클러스터가 아닌 RDS 인스턴스는 DBInstanceIdentifier 차원이다.
    #   (예전에는 클러스터 차원으로만 물어, 인스턴스 대상에서는 값이 없는데도 수집된 것처럼 돌려줬다)
    cw_dimension = _cw_dimension(db_identifier)

    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=5)

    metrics = {
        "timestamp": end_time.isoformat(),
        "db_identifier": db_identifier,
    }

    # CPU Utilization
    try:
        response = cw_client.get_metric_statistics(
            Namespace="AWS/RDS",
            MetricName="CPUUtilization",
            Dimensions=[{"Name": cw_dimension, "Value": db_identifier}],
            StartTime=start_time,
            EndTime=end_time,
            Period=60,
            Statistics=["Average"],
        )
        datapoints = response.get("Datapoints", [])
        if datapoints:
            latest = sorted(datapoints, key=lambda x: x["Timestamp"])[-1]
            metrics["cpu_percent"] = round(latest["Average"], 1)
    except Exception as e:
        metrics["cpu_percent"] = None
        metrics["cpu_error"] = str(e)

    # DB Load (AAS) via Performance Insights
    # ⚠️ PI get_resource_metrics 의 Identifier 는 DBI Resource ID(db-XXXX 시스템 해시)여야 한다.
    #    클러스터/인스턴스 식별자에 "db-" 접두사만 붙이면 ResourceNotFound 가 발생하므로,
    #    db_config.yaml 의 dbi_resource_id 를 전달받아 사용한다(없으면 PI 조회를 건너뛴다).
    try:
        if not dbi_resource_id:
            raise ValueError("dbi_resource_id not provided (db_config.yaml 의 dbi_resource_id 필요) — PI DB Load 조회 건너뜀")
        response = pi_client.get_resource_metrics(
            ServiceType="RDS",
            Identifier=dbi_resource_id,
            MetricQueries=[{"Metric": "db.load.avg"}],
            StartTime=start_time,
            EndTime=end_time,
            PeriodInSeconds=60,
        )
        metric_list = response.get("MetricList", [])
        if metric_list and metric_list[0].get("DataPoints"):
            dps = metric_list[0]["DataPoints"]
            latest_dp = sorted(dps, key=lambda x: x["Timestamp"])[-1]
            metrics["db_load_aas"] = round(latest_dp.get("Value", 0), 2)
    except Exception as e:
        metrics["db_load_aas"] = None
        metrics["db_load_error"] = str(e)

    # Read/Write Latency
    for metric_name in ["ReadLatency", "WriteLatency"]:
        try:
            response = cw_client.get_metric_statistics(
                Namespace="AWS/RDS",
                MetricName=metric_name,
                Dimensions=[{"Name": cw_dimension, "Value": db_identifier}],
                StartTime=start_time,
                EndTime=end_time,
                Period=60,
                Statistics=["Average"],
            )
            datapoints = response.get("Datapoints", [])
            if datapoints:
                latest = sorted(datapoints, key=lambda x: x["Timestamp"])[-1]
                # AWS 반환값은 초 단위 → ms 변환
                key = metric_name.lower().replace("latency", "_latency_ms")
                metrics[key] = round(latest["Average"] * 1000, 2)
        except Exception as e:
            # M-G: 오류를 조용히 무시하지 않고 기록 (baseline 부분 실패 가시화)
            logger.warning("baseline metric 수집 실패: %s", e) if "logger" in dir() else print(f"[baseline] metric 수집 실패: {e}")

    # Connections
    try:
        response = cw_client.get_metric_statistics(
            Namespace="AWS/RDS",
            MetricName="DatabaseConnections",
            Dimensions=[{"Name": cw_dimension, "Value": db_identifier}],
            StartTime=start_time,
            EndTime=end_time,
            Period=60,
            Statistics=["Average"],
        )
        datapoints = response.get("Datapoints", [])
        if datapoints:
            latest = sorted(datapoints, key=lambda x: x["Timestamp"])[-1]
            metrics["connections"] = int(latest["Average"])
    except Exception as e:
        # M-G: 오류 기록
        print(f"[baseline] metric 수집 실패: {e}")

    return metrics


@tool
def capture_baseline(db_identifier: str, dbi_resource_id: str | None = None) -> dict:
    """
    Action 실행 전 Baseline 메트릭을 캡처합니다.

    DB Load, CPU, Latency, Top SQL 등 주요 지표를 기록합니다.
    이 데이터는 Action 이후 비교에 사용됩니다.

    Args:
        db_identifier: Aurora 클러스터 식별자
            (예: "my-aurora-cluster")

    Returns:
        Baseline 스냅샷:
        {
            "baseline_id": "bl-20250115103000",
            "timestamp": "2025-01-15T10:30:00Z",
            "metrics": {
                "cpu_percent": 92.5,
                "db_load_aas": 8.5,
                "read_latency_ms": 15.2,
                "connections": 45
            },
            "status": "CAPTURED"
        }
    """
    baseline_id = f"bl-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"

    metrics = _get_current_metrics(db_identifier, dbi_resource_id)

    return {
        "baseline_id": baseline_id,
        "status": "CAPTURED",
        "db_identifier": db_identifier,
        "dbi_resource_id": dbi_resource_id,
        "metrics": metrics,
        "note": "Baseline captured. Execute your action, then call verify_improvement().",
    }


@tool
def verify_improvement(baseline: dict, wait_seconds: int = 60) -> dict:
    """
    Action 후 메트릭을 재측정하고 Baseline과 비교합니다.

    지정된 시간만큼 대기한 후 동일한 메트릭을 재수집하여
    개선 여부를 판정합니다.

    Args:
        baseline: capture_baseline()의 반환값
            {
                "baseline_id": "bl-...",
                "db_identifier": "my-aurora-cluster",
                "metrics": {...}
            }
        wait_seconds: 재측정까지 대기 시간 (기본 60초, 최소 30초, 최대 300초)

    Returns:
        비교 결과:
        {
            "baseline_id": "bl-...",
            "verdict": "RESOLVED" | "IMPROVED" | "NO_CHANGE" | "DEGRADED",
            "before": {...},
            "after": {...},
            "improvements": {...},
            "wait_seconds": 60
        }
    """
    # 대기 시간 검증
    wait_seconds = max(30, min(wait_seconds, 300))

    db_identifier = baseline.get("db_identifier", "")
    if not db_identifier:
        return {
            "status": "ERROR",
            "reason": "db_identifier not found in baseline data",
        }

    # 대기
    time.sleep(wait_seconds)

    # 재측정
    after_metrics = _get_current_metrics(db_identifier, baseline.get('dbi_resource_id'))
    before_metrics = baseline.get("metrics", {})

    # 비교 및 개선율 계산
    comparison = _format_comparison(before_metrics, after_metrics)

    return {
        "baseline_id": baseline.get("baseline_id", "unknown"),
        "verdict": comparison["verdict"],
        "wait_seconds": wait_seconds,
        "before": before_metrics,
        "after": after_metrics,
        "improvements": comparison["improvements"],
        "summary": comparison["summary"],
    }


def _format_comparison(before: dict, after: dict) -> dict:
    """
    Before/After 메트릭을 비교하고 개선율을 계산합니다.

    Args:
        before: Baseline 메트릭
        after: Action 이후 메트릭

    Returns:
        비교 결과와 verdict
    """
    improvements = {}
    total_improvement_score = 0.0
    metrics_compared = 0

    # 비교 대상 메트릭 (낮을수록 좋은 것들)
    lower_is_better = ["cpu_percent", "db_load_aas", "read_latency_ms", "write_latency_ms"]

    for metric in lower_is_better:
        before_val = before.get(metric)
        after_val = after.get(metric)

        if before_val is not None and after_val is not None and before_val > 0:
            change_pct = round(((before_val - after_val) / before_val) * 100, 1)
            improvements[metric] = {
                "before": before_val,
                "after": after_val,
                "change_pct": change_pct,
                "direction": "improved" if change_pct > 0 else "degraded",
            }
            total_improvement_score += change_pct
            metrics_compared += 1
        elif before_val is not None and after_val is not None and before_val == 0 and after_val > 0:
            # R7-DIAG-025: before=0 → after>0 은 명백한 악화. 비교에서 제외하지 않고 DEGRADED 로 반영.
            improvements[metric] = {
                "before": before_val,
                "after": after_val,
                "change_pct": -100.0,
                "direction": "degraded",
                "note": "0에서 양수로 증가(악화)",
            }
            total_improvement_score += -100.0
            metrics_compared += 1

    # Verdict 판정
    avg_improvement = total_improvement_score / metrics_compared if metrics_compared > 0 else 0

    # AUDIT A08: 비교 가능한 지표가 0개면 NO_CHANGE 가 아니라 INSUFFICIENT_DATA (검증 실패)
    if metrics_compared == 0:
        verdict = "INSUFFICIENT_DATA"
    elif str(before.get("db_identifier", before.get("instance", ""))) and \
            str(before.get("db_identifier", before.get("instance", ""))) != \
            str(after.get("db_identifier", after.get("instance", before.get("db_identifier", before.get("instance", ""))))):
        verdict = "TARGET_MISMATCH"
    elif avg_improvement >= 50:
        verdict = "RESOLVED"
    elif avg_improvement >= 20:
        verdict = "IMPROVED"
    elif avg_improvement >= -10:
        verdict = "NO_CHANGE"
    else:
        verdict = "DEGRADED"

    # R3: CPU 감소만으로는 해결 판정하지 않음 (트래픽 감소·장애 가능) — 대기/지연 지표 확인 필요
    improved_metrics = {m for m, d in improvements.items() if d["change_pct"] > 0}
    if verdict in ("RESOLVED", "IMPROVED") and improved_metrics <= {"cpu_percent"}:
        verdict = "IMPROVED_UNCONFIRMED"
    # R7-DIAG-025: 중대한 악화 지표(0→양수 포함)가 하나라도 있으면 평균 개선만으로 RESOLVED 불가
    degraded_metrics = {m for m, d in improvements.items() if d["change_pct"] <= -50}
    if verdict == "RESOLVED" and degraded_metrics:
        verdict = "IMPROVED_UNCONFIRMED"

    # 요약 문장 생성
    summary_parts = []
    for metric, data in improvements.items():
        if data["change_pct"] > 5:
            summary_parts.append(
                f"{metric}: {data['before']} → {data['after']} ({data['change_pct']:+.1f}%)"
            )

    summary = "; ".join(summary_parts) if summary_parts else "No significant changes detected"

    return {
        "verdict": verdict,
        "improvements": improvements,
        "avg_improvement_pct": round(avg_improvement, 1),
        "summary": summary,
        "recommendation": _get_verdict_recommendation(verdict),
    }


def _get_verdict_recommendation(verdict: str) -> str:
    """Verdict에 따른 후속 조치를 반환합니다."""
    recommendations = {
        "RESOLVED": "Issue resolved. Continue monitoring for 15 minutes.",
        "IMPROVED": "Partial improvement. Consider additional actions or wait for metrics to stabilize.",
        "IMPROVED_UNCONFIRMED": "Only CPU decreased. Confirm with DB load/latency/wait metrics before closing.",
        "INSUFFICIENT_DATA": "No comparable metrics before/after — verification failed, do NOT treat as stable. Re-collect evidence.",
    "TARGET_MISMATCH": "Before/after baselines belong to different targets — comparison rejected.",
    "NO_CHANGE": "No significant improvement. Re-evaluate root cause or try alternative actions.",
        "DEGRADED": "Metrics degraded! Consider rollback. Escalate to human operator immediately.",
    }
    return recommendations.get(verdict, "Unknown verdict. Escalate to human.")
