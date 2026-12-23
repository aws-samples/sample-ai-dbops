"""
Prometheus/AMP (Amazon Managed Prometheus) Tools.

엔진 내부 메트릭 수집: InnoDB, pg_stat, Wait Stats, Memory Clerks.
SigV4 인증으로 AMP 워크스페이스에 PromQL 쿼리 실행.
시계열 데이터 압축 (LTTB 알고리즘, MAX_DATAPOINTS = 50).
"""

from __future__ import annotations

import json
import math
import os
import re
from urllib.parse import quote, urlencode
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import boto3
import numpy as np
import requests
import structlog
import yaml
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

logger = structlog.get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent.parent / "config" / "prometheus_config.yaml"
PROMQL_DIR = Path(__file__).parent.parent / "promql"

# 기본 압축 설정
MAX_DATAPOINTS_FOR_LLM = 50
SUMMARY_STATS = ["min", "max", "avg", "p50", "p95", "p99"]


def _load_config() -> dict[str, Any]:
    """prometheus_config.yaml 로드."""
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def _load_engine_queries(engine: str) -> dict[str, Any]:
    """엔진별 PromQL 쿼리 정의 로드."""
    query_file = PROMQL_DIR / f"{engine.replace('-', '')}_queries.yaml"
    # aurora-postgresql → postgresql_queries.yaml. RDS API 의 엔진 이름(postgres, rds-postgresql, rds-mysql)도 같은 파일이다:
    # 수집기의 지표는 Aurora 와 클러스터가 아닌 RDS 가 같다.
    plain = {"postgres": "postgresql", "rds-postgresql": "postgresql", "rds-mysql": "mysql"}.get(
        engine, engine.replace("aurora-", ""))
    for candidate in [
        PROMQL_DIR / f"{plain}_queries.yaml",
        query_file,
    ]:
        if candidate.exists():
            with open(candidate, encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
    return {}


# promql/{engine}_queries.yaml 의 group 키(core/extended). 키가 없으면 core 로 본다
# (기존 파일은 group 키가 없으므로 기본 조회 집합이 바뀌지 않는다).
METRIC_GROUPS = ("core", "extended", "all")
DEFAULT_METRIC_GROUP = "core"


def _select_metric_group(metric_queries: dict[str, Any], metric_group: str) -> dict[str, Any]:
    """group 키로 조회 집합을 고른다.

    core 만 기본 조회한다 — 감사 인용 지표를 전부 한 호출에 담으면 AMP 질의 수와
    LLM 응답 크기가 엔진당 수십 배로 늘기 때문이다. extended 는 호출자가 명시한다.
    """
    if metric_group == "all":
        return dict(metric_queries)
    return {name: definition for name, definition in metric_queries.items()
            if (definition.get("group") or DEFAULT_METRIC_GROUP) == metric_group}


# ─────────────────────────────────────────────────────────────────────
# AMP 접속 대상 해석 (설정 ↔ 설치 스크립트 환경변수 양립)
# ─────────────────────────────────────────────────────────────────────
#
# 설치 스크립트(deploy-all.sh)는 질의용 base URL 을 AMP_QUERY_ENDPOINT 로, remote_write
# URL 을 AMP_ENDPOINT 로 따로 내보낸다. 질의 경로는 base URL 뒤에 /api/v1/query 를 붙이므로
# remote_write 주소를 쓰면 /api/v1/remote_write/api/v1/query 가 되어 반드시 실패한다.
# 그래서 질의 변수만 읽고, 경로가 붙은 값은 조용히 쓰지 않고 사유를 돌려준다.
# 우선순위는 명시 인자 > prometheus_config.yaml > 환경변수다 — 설정 파일에 값이 있으면
# 운영자가 고른 워크스페이스이므로 주변 환경변수가 그것을 덮지 않는다.

AMP_QUERY_ENDPOINT_ENV = "AMP_QUERY_ENDPOINT"
AMP_REGION_ENVS = ("AWS_REGION", "AWS_DEFAULT_REGION")
DEFAULT_AMP_REGION = "ap-northeast-2"


def _amp_endpoint_from_env() -> tuple[str, str | None]:
    """(endpoint, reject_reason) — 미설정이면 ("", None)."""
    raw = (os.environ.get(AMP_QUERY_ENDPOINT_ENV) or "").strip()
    if not raw:
        return "", None
    candidate = raw.rstrip("/")
    if not candidate.startswith("https://"):
        return "", "%s is not an https:// URL (%r)" % (AMP_QUERY_ENDPOINT_ENV, raw)
    if "/api/v1" in candidate:
        return "", ("%s must be the workspace base URL without /api/v1/... — "
                    "AMP_ENDPOINT (remote_write) cannot be queried (%r)"
                    % (AMP_QUERY_ENDPOINT_ENV, raw))
    return candidate, None


def _resolve_amp_target(
    amp_endpoint: str | None,
    region: str | None,
    config: dict[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """질의 전에 endpoint/region 을 확정한다 — 비어 있으면 요청을 만들지 않는다."""
    amp_cfg = (config if config is not None else _load_config()).get("amp") or {}
    endpoint = str(amp_endpoint or amp_cfg.get("endpoint") or "").strip().rstrip("/")
    source = "argument" if amp_endpoint else ("prometheus_config.yaml" if endpoint else "")
    reject = None
    if not endpoint:
        endpoint, reject = _amp_endpoint_from_env()
        source = AMP_QUERY_ENDPOINT_ENV if endpoint else ""
    env_region = next((os.environ[k] for k in AMP_REGION_ENVS if os.environ.get(k)), "")
    resolved_region = str(region or amp_cfg.get("region") or env_region or DEFAULT_AMP_REGION)
    if not endpoint:
        detail = reject or ("set amp.endpoint in prometheus_config.yaml or export %s"
                            % AMP_QUERY_ENDPOINT_ENV)
        return "", resolved_region, {"error": "AMP endpoint not configured. %s" % detail}
    logger.debug("amp_endpoint_resolved", endpoint=endpoint, source=source,
                 region=resolved_region)
    return endpoint, resolved_region, None


# ─────────────────────────────────────────────────────────────────────
# SigV4 Signed HTTP Requests to AMP
# ─────────────────────────────────────────────────────────────────────


def _sigv4_request(
    method: str,
    url: str,
    params: dict[str, str] | None = None,
    region: str = "ap-northeast-2",
) -> requests.Response:
    """AWS SigV4로 서명된 HTTP 요청을 AMP에 전송.

    Args:
        method: HTTP 메서드 (GET/POST).
        url: AMP API 엔드포인트 URL.
        params: 쿼리 파라미터.
        region: AWS 리전.

    Returns:
        HTTP 응답 객체.
    """
    session = boto3.Session()
    credentials = session.get_credentials().get_frozen_credentials()

    # query string을 URL에 미리 포함시켜 서명한다.
    # AWSRequest(params=...)로 서명한 뒤 requests에 params를 다시 넘기면
    # query string의 순서/인코딩이 달라져 InvalidSignatureException이 날 수 있으므로,
    # 서명 대상 URL과 실제 요청 URL을 동일하게 맞추고 requests에는 params를 넘기지 않는다.
    # SigV4 정규 쿼리 문자열은 공백을 %20 으로 인코딩해야 한다. urlencode 기본값(quote_plus)은 '+' 를 써서
    # 공백이 들어간 PromQL(예: "sum by (pod)", "offset 5m")이 403 InvalidSignature 로 거부된다.
    url_to_sign = f"{url}?{urlencode(params, quote_via=quote, safe='')}" if params else url

    request = AWSRequest(method=method, url=url_to_sign)
    SigV4Auth(credentials, "aps", region).add_auth(request)

    response = requests.request(
        method=method,
        url=url_to_sign,
        params=None,
        headers=dict(request.headers),
        timeout=30,
    )
    response.raise_for_status()
    return response


# ─────────────────────────────────────────────────────────────────────
# PromQL Query Functions
# ─────────────────────────────────────────────────────────────────────


def query_amp(
    promql: str,
    amp_endpoint: str | None = None,
    region: str | None = None,
    time: str | None = None,
) -> dict[str, Any]:
    """AMP에 PromQL 즉시(instant) 쿼리를 실행합니다.

    Args:
        promql: PromQL 쿼리 문자열.
        amp_endpoint: AMP 워크스페이스 엔드포인트 URL.
                      None이면 config에서 로드.
        region: AWS 리전. None이면 config에서 로드.
        time: 평가 시각 (Unix 초 또는 RFC3339). None이면 지금.

    Returns:
        PromQL 쿼리 결과 (status, resultType, result).
    """
    endpoint, region, err = _resolve_amp_target(amp_endpoint, region)
    if err:
        return err

    url = f"{endpoint}/api/v1/query"
    params = {"query": promql}
    if time:
        params["time"] = str(time)

    logger.info("amp_instant_query", promql=promql, endpoint=endpoint)

    response = _sigv4_request("GET", url, params=params, region=region)
    data = response.json()

    return {
        "status": data.get("status"),
        "result_type": data.get("data", {}).get("resultType"),
        "result": data.get("data", {}).get("result", []),
        "query": promql,
    }


def query_amp_range(
    promql: str,
    start: str,
    end: str,
    step: str = "60s",
    amp_endpoint: str | None = None,
    region: str | None = None,
    auto_compress: bool = True,
) -> dict[str, Any]:
    """AMP에 PromQL 범위(range) 쿼리를 실행합니다.

    시계열 결과가 MAX_DATAPOINTS_FOR_LLM을 초과하면 자동 압축합니다.

    Args:
        promql: PromQL 쿼리 문자열.
        start: 시작 시간 (RFC3339 또는 Unix timestamp).
        end: 종료 시간.
        step: 쿼리 해상도 (예: "60s", "5m").
        amp_endpoint: AMP 워크스페이스 엔드포인트 URL.
        region: AWS 리전.
        auto_compress: True이면 50개 초과 시 자동 압축 (기본 True).

    Returns:
        PromQL 범위 쿼리 결과 (압축 적용 시 compressed=True 포함).
    """
    config = _load_config()
    compression_cfg = config.get("compression", {})
    max_points = compression_cfg.get("max_datapoints_for_llm", MAX_DATAPOINTS_FOR_LLM)

    endpoint, region, err = _resolve_amp_target(amp_endpoint, region, config=config)
    if err:
        return err

    url = f"{endpoint}/api/v1/query_range"
    params = {"query": promql, "start": start, "end": end, "step": step}

    logger.info("amp_range_query", promql=promql, start=start, end=end, step=step)

    response = _sigv4_request("GET", url, params=params, region=region)
    data = response.json()

    results = data.get("data", {}).get("result", [])

    # 시계열 압축 적용
    compressed_results = []
    for series in results:
        values = series.get("values", [])
        original_count = len(values)

        if auto_compress and original_count > max_points:
            compressed_values, summary = compress_timeseries(
                values, max_points=max_points
            )
            compressed_results.append(
                {
                    "metric": series.get("metric", {}),
                    "values": compressed_values,
                    "summary": summary,
                    "compressed": True,
                    "original_datapoints": original_count,
                    "compressed_datapoints": len(compressed_values),
                }
            )
        else:
            compressed_results.append(
                {
                    "metric": series.get("metric", {}),
                    "values": values,
                    "compressed": False,
                    "datapoints": original_count,
                }
            )

    return {
        "status": data.get("status"),
        "result_type": data.get("data", {}).get("resultType"),
        "result": compressed_results,
        "query": promql,
        "time_range": {"start": start, "end": end, "step": step},
    }


def _finite_or_none(raw: Any) -> float | None:
    """S24: 샘플 값을 float로 파싱하되 NaN/Inf(분모 0 등)는 None으로 강등한다.
    NaN은 임계 비교에서 항상 False가 되어 '침해 아님'으로 조용히 판정되므로, 값 자체를
    없는 것(None → 상위에서 NO_DATA)으로 처리해 침해 미탐지를 막는다."""
    if raw in (None, ""):
        return None
    try:
        f = float(raw)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def get_engine_metrics(
    engine: str,
    instance: str,
    amp_endpoint: str | None = None,
    region: str | None = None,
    canonical: bool = True,
    account_id: str | None = None,
    region_label: str | None = None,
    max_age_seconds: float | None = None,
    metric_group: Literal["core", "extended", "all"] = "core",
) -> dict[str, Any]:
    """엔진별 핵심 Prometheus 메트릭을 일괄 조회합니다.

    promql/*.yaml에 정의된 쿼리를 사용하여 해당 엔진의
    핵심 메트릭을 한 번에 조회합니다.

    Args:
        engine: DB 엔진 (aurora-postgresql, aurora-mysql, sqlserver, redis).
        instance: 인스턴스 식별자 (PromQL label로 사용).
        amp_endpoint: AMP 엔드포인트 (None이면 config에서 로드).
        region: AWS 리전(서명용).
        canonical: True(기본)면 HA 정규 규약으로 질의한다 — 익스포터 레플리카
            중복을 `max` 로 접고(카운터는 rate 후 max), 신선도를 원본 소스 시각으로
            검증한다. False 면 기존 원시 템플릿을 그대로 질의한다(legacy).
        account_id: 공유 워크스페이스에서 계정을 명시적으로 한정할 때 사용.
        region_label: 공유 워크스페이스에서 리전 라벨을 한정할 때 사용(서명 리전과 별개).
        max_age_seconds: 소스 시각 신선도 허용치(None 이면 ha_canonical.yaml 기본값).
        metric_group: 조회할 질의 집합. core(기본)=엔진 핵심 지표,
            extended=이미 수집 중이지만 핵심 집합에 없는 Custom 지표(감사 인용),
            all=둘 다. promql/{engine}_queries.yaml 의 group 키로 분류된다.

    Returns:
        엔진별 핵심 메트릭 결과 딕셔너리. canonical 경로에서는 메트릭마다
        `observed_at`(원본 소스 시각, 유닉스초)과 `canonical`(변환 정보)이 함께 온다.
    """
    queries = _load_engine_queries(engine)
    if not queries:
        # [AGT-019] {engine}_queries.yaml 미존재. Oracle 은 CloudWatch(oracle_diagnostic_tools) 기반이라
        #   promql 조회를 쓰지 않는 것이 설계이며, 그 외 엔진은 쿼리 정의 누락이다. 조용한 빈 결과 대신 명시.
        return {"status": "UNSUPPORTED_ENGINE",
                "error": f"No PromQL queries defined for engine: {engine}",
                "note": ("promql/{engine}_queries.yaml 이 없다. Oracle 은 PromQL 대신 CloudWatch Database "
                         "Insights 도구(get_oracle_*)를 사용하는 것이 설계상 정상이다. "
                         "참고용 {engine}.yaml(metrics 키 없음)은 로더가 사용하지 않는다.")}

    results: dict[str, Any] = {}
    metric_queries = queries.get("metrics", {})
    if not metric_queries:
        # [AGT-019] 참고용 {engine}.yaml(카테고리 구조, metrics 키 없음)이 로드된 경우 등.
        return {"status": "UNSUPPORTED_ENGINE",
                "error": f"PromQL query file for '{engine}' has no 'metrics' section",
                "note": "에이전트가 사용하는 형식은 metrics: 키를 가진 {engine}_queries.yaml 뿐이다."}

    if metric_group not in METRIC_GROUPS:
        return {"status": "INVALID_METRIC_GROUP",
                "error": "metric_group must be one of %s" % (", ".join(METRIC_GROUPS),),
                "metric_group": metric_group}
    selected = _select_metric_group(metric_queries, metric_group)
    if not selected:
        available = sorted({(d.get("group") or DEFAULT_METRIC_GROUP)
                            for d in metric_queries.values() if isinstance(d, dict)})
        return {"status": "EMPTY_METRIC_GROUP",
                "error": "no queries in metric_group '%s' for engine '%s'" % (metric_group, engine),
                "metric_group": metric_group, "available_metric_groups": available}
    metric_queries = selected

    canonical_cfg = load_ha_canonical_config() if canonical else None

    for metric_name, metric_def in metric_queries.items():
        promql_template = metric_def.get("query", "")
        # HA-01: 라벨 값 이스케이프는 canonical/legacy 양쪽에 적용한다 — 치환 값이
        #   셀렉터를 깨거나 매처를 덧붙이지 못하게 한다.
        promql = render_query_template(promql_template, instance)

        if canonical:
            common = {"threshold": metric_def.get("threshold"),
                      "direction": metric_def.get("direction", "above"),
                      "unit": metric_def.get("unit", ""),
                      "description": metric_def.get("description", "")}
            try:
                res = query_amp_canonical(
                    promql_template=promql_template,
                    instance=instance,
                    amp_endpoint=amp_endpoint,
                    region=region,
                    account_id=account_id,
                    region_label=region_label,
                    max_age_seconds=max_age_seconds,
                    canonical_config=canonical_cfg,
                )
            except Exception as e:
                logger.warning("engine_metric_error", engine=engine, metric=metric_name,
                               error=str(e))
                results[metric_name] = {"status": "ERROR", "value": None, "error": str(e),
                                        "query": promql, **common}
                continue
            entry = {k: v for k, v in res.items() if k != "canonical"}
            entry.update(common)
            entry["canonical"] = res.get("canonical")
            if res.get("status") == "AMBIGUOUS":
                # 기존 계약 유지: 여러 시계열은 단일 값으로 해석하지 않는다.
                entry["status"] = "MULTI_SERIES"
            results[metric_name] = entry
            continue

        try:
            result = query_amp(
                promql=promql,
                amp_endpoint=amp_endpoint,
                region=region,
            )
            # AUDIT M04/A05: 첫 시계열만 고르지 않는다. 상태(OK/NO_DATA/ERROR/AMBIGUOUS)와 라벨을 보존한다.
            if result.get("error"):
                results[metric_name] = {"status": "ERROR", "value": None, "error": result["error"]}
                continue
            series = result.get("result") or []
            common = {"threshold": metric_def.get("threshold"), "direction": metric_def.get("direction", "above"),
                      "unit": metric_def.get("unit", ""), "description": metric_def.get("description", ""),
                      "query": promql}
            if not series:
                results[metric_name] = {"status": "NO_DATA", "value": None, **common}
            elif len(series) == 1:
                v = series[0].get("value", [None, None])
                _val = _finite_or_none(v[1])
                results[metric_name] = {
                    "status": "OK" if _val is not None else "NO_DATA", "value": _val,
                    "labels": series[0].get("metric", {}), **common}
            else:
                results[metric_name] = {
                    "status": "MULTI_SERIES", "value": None, **common,
                    "series": [{"labels": s.get("metric", {}),
                                "value": _finite_or_none(s["value"][1]) if s.get("value") else None}
                               for s in series[:50]],
                    "note": "여러 시계열이 반환됨 — 대상 필터/집계를 명시하지 않으면 단일 값으로 해석하지 않음",
                }
        except Exception as e:
            logger.warning(
                "engine_metric_error", engine=engine, metric=metric_name, error=str(e)
            )
            results[metric_name] = {"status": "ERROR", "value": None, "error": str(e)}

    return {
        "engine": engine,
        "instance": instance,
        "metric_group": metric_group,
        "metrics": results,
    }


# ─────────────────────────────────────────────────────────────────────
# Exporter HA canonical query layer (HA-01)
# ─────────────────────────────────────────────────────────────────────
#
# 2 개의 익스포터 레플리카가 같은 DB 를 독립적으로 스크랩한다. 같은 DB 의 두 샘플은
# 하나의 논리값이어야 하므로, 차트와 AI 판정이 같은 집계 규약을 쓴다(규약 v1,
# rules 소유자와 합의).
#
#   * 레플리카 축은 pod/node/container/endpoint/pod_template_hash 뿐이다. 그 밖의
#     라벨(account_id/region/namespace/job/instance/db_instance/db_engine, datname/
#     relname/wait_type/state ... )은 의미 차원이므로 전부 보존한다.
#   * 집계자는 **max** 다(기존 recording rule·대시보드와 동일, 사용자 확정. avg 로
#     바꾸지 않는다).
#   * 카운터는 **레플리카별 rate 를 먼저 계산한 뒤** max 한다.
#   * 의미적 sum/count 는 레플리카 중복 제거 **이후**에만 적용한다.
#   * 둘 다 살아 있으면 한 값, 하나가 죽으면 살아남은 쪽 값, 둘 다 없으면 NO_DATA
#     (0 으로 채우지 않는다).
#   * 신선도는 평가 시각이 아니라 **원본 소스 시각**으로 판단한다. recording rule
#     평가 시각이나 instant 쿼리의 평가 시각은 소스 시각이 아니다.
#
# 두 평가 경로를 지원한다.
#   1) recorded 경로 — rules 소유자가 발행하는 정규 시계열을 그대로 읽는다. 이름은
#      만들어내지 않고 `prometheus/ha/ha-query-map.json`(rules 소유, 두 저장소 동일)
#      의 리터럴 값을 쓴다: gauge `max`, counter `rate5m`, 소스 시각 `observed_at`.
#   2) query-time 경로 — 맵에 없는 메트릭은 이름을 만들어내지 않고 질의 시점에 같은
#      규약(`max without(<replica labels>)`, rate-then-max)으로 접는다. 소스 시각은
#      `timestamp(<raw>)` 의 min(보수적)으로 읽는다.
#
# 적용 범위: AI 자동 입력은 `get_engine_metrics(canonical=True, 기본)` /
# `query_amp_canonical()` / `evidence_chain`·`baseline_verify` 의 Prometheus 단계만 쓴다.
# 자유 질의 `query_amp`/`query_amp_range` 와 `get_engine_metrics(canonical=False)` 는
# 사람이 쓰는 탈출구/비교용이고 HA 정규화·생존 게이트를 적용하지 않는다 — 자동 판정
# 입력으로 쓰면 죽은 레플리카 값이나 레플리카 중복이 그대로 들어온다.

HA_CANONICAL_PREFIX = "dbha:"
HA_GAUGE_SUFFIX = "max"
HA_COUNTER_SUFFIX = "rate5m"
HA_OBSERVED_AT_SUFFIX = "observed_at"
HA_COUNTER_WINDOW = "5m"
# 규약 v1: 레플리카/스케줄링 축만 떨어뜨린다.
HA_REPLICA_LABELS = ("pod", "node", "container", "endpoint", "pod_template_hash")
# by() 가 없는 sum/count 에 보존할 신원 라벨(규약 v1 carry set). 실제로 없는 라벨로
# 그룹핑해도 결과는 바뀌지 않고(단일 그룹), 있으면 account/region/DB 를 가로질러
# 합산되는 것을 막는다.
HA_IDENTITY_LABELS = ("account_id", "region", "namespace", "job", "instance",
                      "db_instance", "db_engine")
HA_CANONICAL_PATH = PROMQL_DIR / "ha_canonical.yaml"
# 규약 v1 freshness_seconds. 맵이 패키징에서 빠져도 rules 와 같은 창을 쓰도록 90 이다
# (300 으로 넉넉하게 두면 죽은 레플리카의 옛 값이 rules 보다 오래 살아남는다).
HA_DEFAULT_MAX_AGE_SECONDS = 90.0
# 레플리카 생존 조건을 메트릭에 붙일 때 쓰는 조인 라벨/대상 셀렉터(규약 v1).
HA_HEALTH_JOIN_LABELS = ("account_id", "region", "namespace", "job", "instance", "pod")
HA_LIVE_SELECTOR = 'up{db_instance!=""}'
# `or` union 에서 항을 구분하는 임시 라벨. 결과는 min 으로 즉시 접히므로 외부로 나가지
# 않지만, 실제 소스 라벨과 충돌하지 않는 이름을 쓴다.
HA_SOURCE_TAG_LABEL = "ha_src"
# CloudWatch/YACE 계열은 익스포터 이중화 대상이 아니다 — DB 익스포터 건강으로 게이트하지
# 않는다(규약의 cloudwatch_note 와 동일).
HA_UNGATED_PREFIXES = ("aws_", "rds:", "elasticache:", "dynamodb:")
# 소스 시각이 평가 시각보다 미래면 시계 오차이거나 이벤트 시각이다 — 신선하다고 보지 않는다.
HA_FUTURE_TOLERANCE_SECONDS = 1.0

_HA_RANGE_FUNCS = ("rate", "irate", "increase")
_HA_PLAIN_AGGREGATORS = ("sum", "min", "max", "avg", "count", "group")
# 첫 인자가 파라미터인 집계자 — by() 를 주입하지 않는다(의미가 달라진다).
_HA_PARAM_AGGREGATORS = ("topk", "bottomk", "quantile", "count_values", "limitk", "limit_ratio")
_HA_KEYWORDS = {
    "by", "without", "on", "ignoring", "group_left", "group_right",
    "and", "or", "unless", "atan2", "offset", "bool", "start", "end",
    "inf", "nan", "Inf", "NaN",
}
_HA_METRIC_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_HA_RECORDED_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_HA_SELECTOR_ONLY_RE = re.compile(
    r"\s*(?P<name>[a-zA-Z_][a-zA-Z0-9_]*)\s*(?P<braces>\{[^{}]*\})?"
    r"\s*\[\s*(?P<window>[0-9]+[smhdwy])\s*\]\s*$"
)


def escape_label_value(value: Any) -> str:
    """PromQL 라벨 값 이스케이프.

    템플릿 치환으로 들어온 값이 셀렉터를 깨거나(따옴표) 매처를 덧붙이지(쉼표/중괄호)
    못하게 한다. Prometheus 라벨 값은 이스케이프 문자열이므로 역슬래시/따옴표/제어
    문자만 처리하면 충분하다.
    """
    text = "" if value is None else str(value)
    mapping = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
    return "".join(mapping.get(ch, ch) for ch in text)


def _ha_load_query_map(map_path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """rules 소유 `ha-query-map.json` 로드(없으면 빈 맵 = query-time 경로만).

    이 파일은 rules 소유자가 발행하며 두 저장소에서 동일하다. 여기서는 **읽기만**
    하고, 없는 이름을 추측해서 만들지 않는다.
    """
    if not map_path.exists():
        return {}, {}
    with open(map_path, encoding="utf-8") as f:
        raw = json.load(f)
    entries = raw.get("metrics", raw) if isinstance(raw, dict) else {}
    contract = raw.get("contract") or {} if isinstance(raw, dict) else {}
    if contract and str(contract.get("aggregator", "max")) != "max":
        # 사용자 확정 사항: 집계자는 max 다. 맵이 다른 집계자를 선언하면 조용히 따르지 않는다.
        raise ValueError(f"{map_path}: contract.aggregator must be 'max', "
                         f"got {contract.get('aggregator')!r}")
    if contract and str(contract.get("observed_at_unit", "unix_seconds")) != "unix_seconds":
        raise ValueError(f"{map_path}: contract.observed_at_unit must be 'unix_seconds', "
                         f"got {contract.get('observed_at_unit')!r}")
    if not isinstance(entries, dict):
        raise ValueError(f"{map_path}: expected an object of raw_metric -> entry")
    out: dict[str, dict[str, Any]] = {}
    for leaf, entry in entries.items():
        if not (isinstance(leaf, str) and _HA_METRIC_NAME_RE.match(leaf)):
            raise ValueError(f"{map_path}: invalid raw metric key {leaf!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"{map_path}: entry for {leaf!r} is not an object")
        clean: dict[str, Any] = {
            "kind": str(entry.get("kind") or ""),
            # rate_safe 는 `:max`(누적 카운터 스냅샷)를 소비자가 rate() 로 감싸도 되는지를
            # 뜻한다. 이 모듈은 recorded 이름을 절대 rate() 로 감싸지 않으므로 사실로만 남긴다.
            "rate_safe": bool(entry.get("rate_safe", False)),
            "engine": str(entry.get("engine") or ""),
        }
        for key in (HA_GAUGE_SUFFIX, HA_COUNTER_SUFFIX, HA_OBSERVED_AT_SUFFIX):
            name = entry.get(key)
            if name is None:
                continue
            if not (isinstance(name, str) and _HA_RECORDED_NAME_RE.match(name)):
                raise ValueError(f"{map_path}: {leaf!r}.{key} is not a valid metric name: {name!r}")
            clean[key] = name
        out[leaf] = clean
    return out, contract


def load_ha_canonical_config(path: Path | None = None) -> dict[str, Any]:
    """`promql/ha_canonical.yaml`(정책) + rules 소유 쿼리 맵(이름)을 함께 로드."""
    target = Path(path) if path is not None else HA_CANONICAL_PATH
    data: dict[str, Any] = {}
    if target.exists():
        with open(target, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    recorded = data.get("recorded") or {}
    raw_mode = recorded.get("mode", "auto")
    # YAML 은 따옴표 없는 `off`/`no` 를 boolean False 로 읽는다 — 설정 파일에서
    # 흔한 실수이므로 조용히 거부하지 않고 명시적으로 해석한다.
    mode = "off" if raw_mode is False else str(raw_mode)
    if mode not in ("auto", "off"):
        raise ValueError(f"{target}: recorded.mode must be 'auto' or 'off', got {raw_mode!r}")
    map_path = Path(recorded.get("map_path") or "")
    if not map_path.is_absolute():
        map_path = (target.parent / (recorded.get("map_path") or "")).resolve()
    query_map, contract = _ha_load_query_map(map_path) if mode == "auto" else ({}, {})
    # 우선순위: ha_canonical.yaml 에 명시한 값 > rules 소유 맵의 contract > 모듈 기본값.
    # 맵의 contract 를 기본으로 쓰므로 라벨/신선도 규약이 두 곳에서 갈라지지 않는다.
    stripped = data.get("replica_labels") or contract.get("stripped_labels") or HA_REPLICA_LABELS
    join = (data.get("health_join_labels") or contract.get("health_join_labels")
            or HA_HEALTH_JOIN_LABELS)
    live_selector = (data.get("live_selector") or contract.get("live_selector")
                     or HA_LIVE_SELECTOR)
    carry = (data.get("identity_labels") or contract.get("consumer_carry_labels")
             or HA_IDENTITY_LABELS)
    max_age = data.get("max_age_seconds")
    if max_age is None:
        max_age = contract.get("freshness_seconds") or HA_DEFAULT_MAX_AGE_SECONDS
    return {
        "recorded_mode": mode,
        "query_map": query_map,
        "contract": contract,
        "map_path": str(map_path),
        "map_present": bool(query_map),
        "replica_labels": tuple(stripped),
        "identity_labels": tuple(carry),
        "health_join_labels": tuple(join),
        "live_selector": str(live_selector),
        "max_age_seconds": float(max_age),
        "source": str(target),
    }


class _HaContext:
    """변환 1 회의 규약 + 수집된 사실."""

    def __init__(
        self,
        query_map: dict[str, dict[str, Any]],
        replica_labels: tuple[str, ...],
        identity_labels: tuple[str, ...],
        extra_matchers: tuple[tuple[str, str], ...],
        scope_aggregations: bool,
        max_age_seconds: float = HA_DEFAULT_MAX_AGE_SECONDS,
        health_join_labels: tuple[str, ...] = HA_HEALTH_JOIN_LABELS,
        live_selector: str = HA_LIVE_SELECTOR,
    ) -> None:
        self.query_map = query_map
        self.replica_labels = replica_labels
        self.identity_labels = identity_labels
        self.extra_matchers = extra_matchers
        self.scope_aggregations = scope_aggregations
        self.max_age_seconds = float(max_age_seconds)
        self.health_join_labels = tuple(health_join_labels)
        self.live_selector = str(live_selector)
        self.gated: list[str] = []             # 레플리카별 생존 게이트를 적용한 leaf
        self.ungated: list[str] = []           # 게이트 제외(CloudWatch 계열) leaf
        self.recorded: dict[str, str] = {}     # raw leaf -> 사용한 recorded 이름
        self.observed: dict[str, str] = {}     # raw leaf -> recorded 소스시각 이름
        self.wrapped: list[str] = []           # query-time 로 접은 leaf
        self.notes: list[str] = []
        self.scoped_aggregations = 0

    @property
    def without_clause(self) -> str:
        return ", ".join(self.replica_labels)

    def liveness(self, leaf: str, labels: str, value_expr: str | None = None) -> str:
        """레플리카 **개별** 생존 조건 — max 집계보다 **먼저** 적용한다.

        `recording-rules-ha-canonical.yaml` 의 술어를 그대로 쓴다(패리티):
        스크랩 성공(`up == 1`) + up 샘플 나이 + 원시 샘플 나이 + NaN/Inf 제외.
        죽은 익스포터의 마지막 샘플은 Prometheus lookback 동안 계속 조회되므로, 게이트
        없이 max 를 하면 '죽은 레플리카의 높은 옛 값'이 '살아있는 레플리카의 낮은 현재
        값'을 가린다. up 이 0 인데 원시 샘플만 아직 신선한 경우도 같은 이유로 제외한다.
        값 질의와 소스시각 질의가 같은 조건을 써야 둘이 어긋나지 않는다.
        """
        if self.is_ungated(leaf):
            return ""
        self.gated.append(leaf)
        expr = value_expr or f"{leaf}{labels}"
        age = _ha_num(self.max_age_seconds)
        return (
            f"and on({', '.join(self.health_join_labels)}) "
            f"(({self.live_selector} == 1) "
            f"and ((time() - timestamp({self.live_selector})) <= {age})) "
            f"and ((time() - timestamp({leaf}{labels})) <= {age}) "
            f"and ({expr} == {expr}) "
            f"and (abs({expr}) != +Inf)"
        )

    def is_ungated(self, leaf: str) -> bool:
        """CloudWatch/YACE 계열은 익스포터 건강으로 게이트하지 않는다(규약 명시)."""
        if leaf.startswith(HA_UNGATED_PREFIXES):
            if leaf not in self.ungated:
                self.ungated.append(leaf)
                self.notes.append(f"{leaf}: CloudWatch-sourced, not gated on DB exporter health")
            return True
        return False


def _ha_num(value: float) -> str:
    """PromQL 리터럴 — 정수는 정수로 쓴다(90.0 같은 표기 노이즈 방지)."""
    f = float(value)
    return str(int(f)) if f.is_integer() else repr(f)


def _ha_skip_ws(expr: str, i: int) -> int:
    while i < len(expr) and expr[i].isspace():
        i += 1
    return i


def _ha_skip_string(expr: str, i: int) -> int:
    quote = expr[i]
    i += 1
    while i < len(expr):
        if expr[i] == "\\" and quote != "`":
            i += 2
            continue
        if expr[i] == quote:
            return i + 1
        i += 1
    raise ValueError(f"unterminated string literal in PromQL: {expr!r}")


def _ha_match_close(expr: str, i: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    while i < len(expr):
        ch = expr[i]
        if ch in "\"'`":
            i = _ha_skip_string(expr, i)
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError(f"unbalanced {open_ch!r} in PromQL: {expr!r}")


def _ha_split_matchers(braces: str) -> list[str]:
    """`{a="1",b="2"}` 내용을 최상위 쉼표로 분해."""
    inner = braces[1:-1]
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch in "\"'`":
            j = _ha_skip_string(inner, i)
            buf.append(inner[i:j])
            i = j
            continue
        if ch == ",":
            parts.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return [p for p in parts if p]


def _ha_matcher_label(matcher: str) -> str:
    m = re.match(r"\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(=~|!~|!=|=)", matcher)
    return m.group(1) if m else ""


def _ha_render_matchers(braces: str | None, ctx: _HaContext) -> str:
    """레플리카 라벨 매처를 떼고 account/region 범위를 명시적으로 덧붙인다."""
    matchers = _ha_split_matchers(braces) if braces else []
    kept = [m for m in matchers if _ha_matcher_label(m) not in ctx.replica_labels]
    for dropped in (m for m in matchers if _ha_matcher_label(m) in ctx.replica_labels):
        # 레플리카 1 개를 고정하던 매처는 정규 규약과 양립하지 않는다(값이 한 레플리카에
        # 묶여 그 레플리카가 죽으면 조용히 결측이 된다). 떼어내고 사실로 남긴다.
        ctx.notes.append(f"dropped replica matcher: {dropped}")
    present = {_ha_matcher_label(m) for m in kept}
    for label, value in ctx.extra_matchers:
        if label not in present:
            kept.append(f'{label}="{escape_label_value(value)}"')
    return "{" + ",".join(kept) + "}" if kept else ""


def _ha_recorded_name(ctx: _HaContext, leaf: str, suffix: str) -> str | None:
    """맵에 있는 **리터럴** recorded 이름만 돌려준다(이름을 만들지 않는다)."""
    entry = ctx.query_map.get(leaf)
    if not entry:
        return None
    name = entry.get(suffix)
    if suffix == HA_COUNTER_SUFFIX and not name:
        # 누적 카운터용 rate5m 시계열이 없다 — 이름을 추측하지 않고 query-time 으로 간다.
        ctx.notes.append(f"{leaf}: no rate5m series in the query map")
        return None
    if (suffix == HA_GAUGE_SUFFIX and name
            and str(entry.get("kind")) == "counter"):
        # 카운터의 `:max` 는 누적값 스냅샷이다(기존 legacy 의미 유지). rate 가 아니다.
        ctx.notes.append(f"{leaf}: counter snapshot via :max (not a rate)")
    if name:
        observed = entry.get(HA_OBSERVED_AT_SUFFIX)
        if observed:
            ctx.observed[leaf] = observed
    return name


def _ha_counter_replacement(func: str, inner: str, ctx: _HaContext) -> str | None:
    """`rate(x{...}[5m])` 하나만 들어 있으면 정규 형태로 바꾼다."""
    m = _HA_SELECTOR_ONLY_RE.match(inner)
    if not m:
        return None
    leaf, braces, window = m.group("name"), m.group("braces"), m.group("window")
    if leaf in _HA_KEYWORDS:
        return None
    labels = _ha_render_matchers(braces, ctx)
    if func == "rate" and window == HA_COUNTER_WINDOW:
        recorded = _ha_recorded_name(ctx, leaf, HA_COUNTER_SUFFIX)
        if recorded:
            ctx.recorded[leaf] = recorded
            return f"{recorded}{labels}"
    elif leaf in ctx.query_map:
        # 윈도/함수가 recorded 계약(rate[5m])과 다르면 이름을 바꿔치지 않는다 —
        # 의미가 달라진다. query-time 경로로 같은 규약만 적용한다.
        ctx.notes.append(f"{func}({leaf}[{window}]): window/function differs from rate5m contract")
    ctx.wrapped.append(leaf)
    value_expr = f"{func}({leaf}{labels}[{window}])"
    gate = ctx.liveness(leaf, labels, value_expr)
    # rate 는 레플리카별로 계산한 **뒤** 생존 게이트를 걸고, 그 다음 max 로 접는다.
    body = f"{value_expr} {gate}".strip()
    return f"max without({ctx.without_clause}) ({body})"


def _ha_scan(expr: str, ctx: _HaContext) -> str:
    out: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        ch = expr[i]
        if ch in "\"'`":
            j = _ha_skip_string(expr, i)
            out.append(expr[i:j])
            i = j
            continue
        if ch == "{":
            # 이름 없는 셀렉터(`{__name__=~"..."}`) — 정규 이름으로 바꿀 수 없다.
            j = _ha_match_close(expr, i, "{", "}")
            out.append(_ha_render_matchers(expr[i:j], ctx) or "{}")
            i = j
            continue
        if ch.isdigit():
            j = i
            while j < n and (expr[j].isalnum() or expr[j] == "."):
                j += 1
            out.append(expr[i:j])
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (expr[j].isalnum() or expr[j] in "_:"):
                j += 1
            name = expr[i:j]
            k = _ha_skip_ws(expr, j)
            if name in _HA_KEYWORDS:
                out.append(name)
                if k < n and expr[k] == "(":
                    close = _ha_match_close(expr, k, "(", ")")
                    out.append(expr[j:close])    # 그룹핑 라벨 목록은 그대로 둔다
                    i = close
                    continue
                i = j
                continue
            if k < n and expr[k] == "(":
                close = _ha_match_close(expr, k, "(", ")")
                inner = expr[k + 1:close - 1]
                if name in _HA_RANGE_FUNCS:
                    replacement = _ha_counter_replacement(name, inner, ctx)
                    if replacement is not None:
                        out.append(replacement)
                        i = close
                        continue
                scanned = _ha_scan(inner, ctx)
                if (name in _HA_PLAIN_AGGREGATORS and ctx.scope_aggregations
                        and not re.match(r"\s*(by|without)\b", expr[close:])):
                    # by() 없는 의미적 sum/count 는 레플리카 중복 제거 **이후** 단계이고,
                    # 신원 라벨을 지우면 account/region/DB 를 가로질러 합산된다.
                    ctx.scoped_aggregations += 1
                    out.append(f"{name} by ({', '.join(ctx.identity_labels)}) ({scanned})")
                else:
                    out.append(f"{name}{expr[j:k]}({scanned})")
                i = close
                continue
            if (name in _HA_PLAIN_AGGREGATORS or name in _HA_PARAM_AGGREGATORS) and re.match(
                    r"\s*(by|without)\b", expr[j:]):
                # `count by (datname) (...)` — 집계자 뒤에 그룹핑 수정자가 먼저 온다.
                # 메트릭 셀렉터가 아니므로 그대로 두고, by() 가 이미 있으니 범위도 덧붙이지 않는다.
                out.append(name)
                i = j
                continue
            # 메트릭 셀렉터
            braces = None
            k2 = k
            if k2 < n and expr[k2] == "{":
                b_end = _ha_match_close(expr, k2, "{", "}")
                braces = expr[k2:b_end]
                k2 = b_end
            k3 = _ha_skip_ws(expr, k2)
            rng = None
            if k3 < n and expr[k3] == "[":
                r_end = _ha_match_close(expr, k3, "[", "]")
                rng = expr[k3:r_end]
                k2 = r_end
            labels = _ha_render_matchers(braces, ctx)
            if ":" in name:
                # 이미 recorded/정규 이름이다 — 다시 감싸지 않는다.
                out.append(f"{name}{labels}{rng or ''}")
                i = k2
                continue
            if rng is not None:
                # rate() 없이 range 가 붙은 식(서브쿼리 입력 등)은 의미를 바꾸지 않기 위해 둔다.
                ctx.notes.append(f"{name}{rng}: range vector left untransformed")
                out.append(f"{name}{labels}{rng}")
                i = k2
                continue
            recorded = _ha_recorded_name(ctx, name, HA_GAUGE_SUFFIX)
            if recorded:
                ctx.recorded[name] = recorded
                out.append(f"{recorded}{labels}")
            else:
                ctx.wrapped.append(name)
                gate = ctx.liveness(name, labels)
                body = f"{name}{labels} {gate}".strip()
                out.append(f"max without({ctx.without_clause}) ({body})")
            i = k2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def render_query_template(template: str, instance: str) -> str:
    """`{{instance}}` 치환 — 라벨 값은 항상 이스케이프한다."""
    if not isinstance(template, str):
        raise TypeError("template must be a string")
    return template.replace("{{instance}}", escape_label_value(instance))


def to_canonical(
    promql: str,
    canonical_config: dict[str, Any] | None = None,
    account_id: str | None = None,
    region_label: str | None = None,
    scope_aggregations: bool = True,
) -> tuple[str, dict[str, Any]]:
    """치환이 끝난 원시 PromQL 을 HA 정규 형태로 변환한다.

    Returns:
        (변환된 PromQL, 변환 정보). 정보에는 recorded 로 바꾼 leaf→이름, query-time
        으로 접은 leaf, 주의 사항, 신원 라벨 범위 적용 횟수가 들어간다.
    """
    cfg = canonical_config if canonical_config is not None else load_ha_canonical_config()
    extra: list[tuple[str, str]] = []
    if account_id:
        extra.append(("account_id", account_id))
    if region_label:
        extra.append(("region", region_label))
    ctx = _HaContext(
        query_map=dict(cfg.get("query_map") or {}),
        replica_labels=tuple(cfg.get("replica_labels") or HA_REPLICA_LABELS),
        identity_labels=tuple(cfg.get("identity_labels") or HA_IDENTITY_LABELS),
        extra_matchers=tuple(extra),
        scope_aggregations=bool(scope_aggregations),
        max_age_seconds=float(cfg.get("max_age_seconds") or HA_DEFAULT_MAX_AGE_SECONDS),
        health_join_labels=tuple(cfg.get("health_join_labels") or HA_HEALTH_JOIN_LABELS),
        live_selector=str(cfg.get("live_selector") or HA_LIVE_SELECTOR),
    )
    transformed = _ha_scan(promql, ctx)
    recorded_leaves = sorted(ctx.recorded)
    query_time_leaves = sorted(set(ctx.wrapped))
    if recorded_leaves and query_time_leaves:
        coverage = "mixed"
    elif recorded_leaves:
        coverage = "recorded"
    elif query_time_leaves:
        coverage = "query_time"
    else:
        coverage = "none"
    info = {
        "coverage": coverage,
        "recorded_leaves": recorded_leaves,
        "recorded_names": dict(ctx.recorded),
        "observed_at_names": dict(ctx.observed),
        "query_time_leaves": query_time_leaves,
        "notes": sorted(set(ctx.notes)),
        "replica_labels": list(ctx.replica_labels),
        "aggregator": "max",
        "scoped_aggregations": ctx.scoped_aggregations,
        "identity_labels": list(ctx.identity_labels),
        "leaves": sorted(set(recorded_leaves) | set(query_time_leaves)),
        "account_id": account_id or None,
        "region_label": region_label or None,
        "max_age_seconds": ctx.max_age_seconds,
        "health_join_labels": list(ctx.health_join_labels),
        "live_selector": ctx.live_selector,
        # query-time leaf 는 레플리카별 생존 게이트를 거친다. recorded leaf 는 rules 가
        # 발행 단계에서 같은 조건을 적용한 계열이다(소비자가 다시 걸지 않는다).
        "liveness_gated_leaves": sorted(set(ctx.gated)),
        "ungated_leaves": sorted(set(ctx.ungated)),
        "liveness_gate": ("per_replica_up_and_source_age" if ctx.gated
                          else "ungated_cloudwatch" if ctx.ungated
                          else "recorded_rules"),
        "liveness_predicate": "up==1 + up age + raw sample age + NaN/Inf exclusion",
    }
    return transformed, info


def build_observed_at_query(
    info: dict[str, Any],
    instance: str,
    account_id: str | None = None,
    region_label: str | None = None,
) -> str | None:
    """값과 함께 읽을 **원본 소스 시각** 질의(유닉스초).

    recorded leaf 는 rules 가 발행하는 `observed_at` 시계열을, query-time leaf 는
    `timestamp(<raw>)` 을 쓴다. 여러 leaf 가 섞이면 가장 **오래된**(min) 소스 시각을
    택한다 — 가장 보수적인 신선도 판단이다.

    경로별로 먼저 집계하지 않는다. `timestamp()` 는 `__name__` 을 떨어뜨려 서로 다른
    leaf 의 결과가 같은 라벨 집합이 되고, `or` 는 **왼쪽과 라벨이 같은 오른쪽 계열을
    버린다**. 그러면 더 오래된 소스 시각이 사라져 min 이 보수적이지 않게 된다. 따라서
    각 항에 구분 라벨(`ha_src`)을 붙여 union 한 뒤 **한 번만** min 으로 접는다.
    """
    matchers = [f'instance="{escape_label_value(instance)}"']
    if account_id:
        matchers.append(f'account_id="{escape_label_value(account_id)}"')
    if region_label:
        matchers.append(f'region="{escape_label_value(region_label)}"')
    selector = ",".join(matchers)
    recorded_names = info.get("recorded_names") or {}
    observed_names = info.get("observed_at_names") or {}
    # recorded leaf 중 소스시각 시계열 이름이 맵에 있는 것만 그 이름을 쓴다. 없는 이름을
    # 만들어내지 않고, 대신 원시 메트릭의 timestamp() 로 읽는다(항상 존재한다).
    recorded_obs = sorted({observed_names[leaf] for leaf in recorded_names if leaf in observed_names})
    raw_leaves = sorted(set(info.get("query_time_leaves") or [])
                        | {leaf for leaf in recorded_names if leaf not in observed_names})
    max_age = float(info.get("max_age_seconds") or HA_DEFAULT_MAX_AGE_SECONDS)
    # 소스 시각도 값과 **같은** 술어로 거른다(rules 의 observed_at 규칙과 동일한 형태).
    terms: list[str] = []
    if recorded_obs:
        # rules 가 생존 소스만 모아 발행한 계열이다(규약: 모든 소스 사망 → 빈 벡터).
        terms.append(f'{{__name__=~"{"|".join(recorded_obs)}",{selector}}}')
    if raw_leaves:
        # 값 질의와 **동일한** 레플리카별 생존 조건을 쓴다. 게이트를 빼면 죽은 레플리카의
        # 옛 샘플 시각이 min 으로 뽑혀 값/시각 판단이 서로 어긋난다.
        join = ", ".join(info.get("health_join_labels") or HA_HEALTH_JOIN_LABELS)
        live = str(info.get("live_selector") or HA_LIVE_SELECTOR)
        age = _ha_num(max_age)
        ungated = set(info.get("ungated_leaves") or [])
        for leaf in raw_leaves:
            sel = f"{leaf}{{{selector}}}"
            if leaf in ungated:
                # CloudWatch 계열 — 익스포터 건강으로 게이트하지 않는다(값 질의와 동일).
                terms.append(f"(timestamp({sel}))")
                continue
            # 게이트는 timestamp() **밖**에 건다. `timestamp(leaf and <gate>)` 는 이항
            # 연산 결과의 샘플 시각(=평가 시각)을 돌려주므로 원본 샘플 시각이 사라진다
            # (promtool 로 확인: gate-inside=240(평가시각) vs gate-outside=210(원본)).
            terms.append(
                f"((timestamp({sel}) "
                f"and on({join}) (({live} == 1) "
                f"and ((time() - timestamp({live})) <= {age})) "
                f"and on({join}) ((time() - timestamp({sel})) <= {age})))"
            )
    if not terms:
        return None
    if len(terms) == 1:
        return f"min({terms[0]})"
    # 항마다 고유 라벨을 붙여 `or` 가 같은 라벨 집합의 계열을 버리지 못하게 한다.
    tagged = [f'label_replace({term}, "{HA_SOURCE_TAG_LABEL}", "{i}", "", "")'
              for i, term in enumerate(terms)]
    return f"min({' or '.join(tagged)})"


def _ha_single_value(series: list[dict[str, Any]]) -> tuple[float | None, float | None, str]:
    """단일 시계열 값/평가 시각을 꺼낸다. 0 건은 NO_DATA, 2 건 이상은 AMBIGUOUS."""
    if not series:
        return None, None, "NO_DATA"
    if len(series) > 1:
        return None, None, "AMBIGUOUS"
    pair = series[0].get("value", [None, None])
    try:
        eval_ts = float(pair[0]) if pair and pair[0] is not None else None
    except (TypeError, ValueError):
        eval_ts = None
    raw = pair[1] if pair else None
    if raw in (None, ""):
        return None, eval_ts, "NO_DATA"
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, eval_ts, "NO_DATA"
    if not math.isfinite(value):
        # NaN/±Inf 는 비교 가능한 크기가 아니다 — 0 으로 바꾸지 않고 결측으로 둔다.
        return None, eval_ts, "NO_DATA"
    return value, eval_ts, "OK"


def query_amp_canonical(
    promql_template: str,
    instance: str,
    amp_endpoint: str | None = None,
    region: str | None = None,
    account_id: str | None = None,
    region_label: str | None = None,
    max_age_seconds: float | None = None,
    canonical_config: dict[str, Any] | None = None,
    scope_aggregations: bool = True,
) -> dict[str, Any]:
    """HA 정규 규약으로 instant 쿼리 1 건을 수행한다.

    값은 레플리카 중복이 제거된 단일 논리값이고, 신선도는 **원본 소스 시각**으로
    판단한다. 소스 시각을 확인할 수 없거나 낡았으면 값을 쓰지 않고 `NO_DATA` 로
    떨어뜨린다(0 으로 채우지 않는다). 집계 후에도 시계열이 2 건 이상이면
    `AMBIGUOUS` 이고 첫 값을 고르지 않는다.

    Returns:
        status: OK | NO_DATA | AMBIGUOUS | ERROR 와 value / observed_at(유닉스초) /
        observed_at_iso / query / canonical(변환 정보).
    """
    cfg = canonical_config if canonical_config is not None else load_ha_canonical_config()
    rendered = render_query_template(promql_template, instance)
    try:
        promql, info = to_canonical(
            rendered,
            canonical_config=cfg,
            account_id=account_id,
            region_label=region_label,
            scope_aggregations=scope_aggregations,
        )
    except ValueError as e:
        return {"status": "ERROR", "value": None, "observed_at": None, "observed_at_iso": "",
                "query": rendered, "error": f"PromQL transform failed: {e}", "canonical": None}

    result = query_amp(promql=promql, amp_endpoint=amp_endpoint, region=region)
    if result.get("error"):
        return {"status": "ERROR", "value": None, "observed_at": None, "observed_at_iso": "",
                "query": promql, "error": result["error"], "canonical": info, "series_count": 0}

    series = result.get("result") or []
    value, eval_ts, status = _ha_single_value(series)
    out: dict[str, Any] = {
        "status": status,
        "value": value,
        "observed_at": None,
        "observed_at_iso": "",
        "query": promql,
        "labels": series[0].get("metric", {}) if len(series) == 1 else {},
        "series_count": len(series),
        "canonical": info,
    }
    if len(series) > 1:
        # 모호성은 보존한다 — 첫 시계열을 대상 값으로 고르지 않는다.
        out["series"] = [{"labels": s.get("metric", {})} for s in series[:50]]
        out["note"] = ("정규 집계 후에도 여러 시계열이다 — 필터가 두 개 이상의 DB/계정을 "
                       "가리킨다. 단일 값으로 해석하지 않는다.")
        return out

    observed_query = build_observed_at_query(info, instance, account_id, region_label)
    out["observed_at_query"] = observed_query
    if observed_query is None:
        # 소스 시각을 읽을 수 없다. 메트릭 leaf 가 하나라도 있으면 신선도를 증명하지 못한
        # 값이므로 쓰지 않는다. leaf 가 전혀 없는 식(상수/스칼라 등 익스포터 소스가 아닌
        # 질의)만 예외로 둔다 — CloudWatch 경로는 자체 datapoint 시각을 따로 가진다.
        if info.get("leaves"):
            out["status"] = "NO_DATA"
            out["value"] = None
            out["reason"] = "no_source_timestamp_query"
            return out
        out["source_proof"] = "not_applicable_no_exporter_leaf"
        return out

    ts_result = query_amp(promql=observed_query, amp_endpoint=amp_endpoint, region=region)
    if ts_result.get("error"):
        return {**out, "status": "ERROR", "value": None, "error": ts_result["error"]}
    observed, _eval, ts_status = _ha_single_value(ts_result.get("result") or [])
    if observed is not None and observed <= 0:
        observed = None
    out["observed_at"] = observed
    if observed is not None:
        out["observed_at_iso"] = datetime.fromtimestamp(observed, tz=timezone.utc).isoformat()
    if status != "OK":
        return out

    limit = (cfg.get("max_age_seconds", HA_DEFAULT_MAX_AGE_SECONDS)
             if max_age_seconds is None else max_age_seconds)
    if observed is None:
        out["status"] = "NO_DATA"
        out["value"] = None
        out["reason"] = ("ambiguous_source_timestamp" if ts_status == "AMBIGUOUS"
                         else "unverifiable_source_timestamp")
        return out
    reference = eval_ts if eval_ts is not None else datetime.now(timezone.utc).timestamp()
    out["reference_time"] = reference
    out["age_seconds"] = reference - observed
    if observed > reference + HA_FUTURE_TOLERANCE_SECONDS:
        out["status"] = "NO_DATA"
        out["value"] = None
        out["reason"] = "source_timestamp_in_future"
        return out
    if limit and (reference - observed) > float(limit):
        out["status"] = "NO_DATA"
        out["value"] = None
        out["reason"] = "stale_source_timestamp"
    return out

# ─────────────────────────────────────────────────────────────────────
# Timeseries Compression (LTTB Algorithm)
# ─────────────────────────────────────────────────────────────────────


def compress_timeseries(
    values: list[list[float | str]],
    max_points: int = MAX_DATAPOINTS_FOR_LLM,
) -> tuple[list[list[float | str]], dict[str, float]]:
    """대용량 시계열 데이터를 LLM 컨텍스트에 적합하게 압축합니다.

    LTTB (Largest Triangle Three Buckets) 알고리즘을 사용하여
    시각적으로 중요한 포인트를 보존하면서 데이터를 축소합니다.
    급변점(spike/drop)은 반드시 보존됩니다.

    Args:
        values: [[timestamp, value], ...] 형태의 시계열 데이터.
        max_points: 압축 후 최대 데이터포인트 수 (기본 50).

    Returns:
        (compressed_values, summary_stats) 튜플.
        summary_stats: min, max, avg, p50, p95, p99 포함.
    """
    if len(values) <= max_points:
        numeric_values = [float(v[1]) for v in values if v[1] is not None]
        summary = _compute_summary(numeric_values)
        return values, summary

    # numpy 배열로 변환
    timestamps = np.array([float(v[0]) for v in values])
    numeric_vals = np.array([float(v[1]) if v[1] is not None else 0.0 for v in values])

    # 요약 통계 계산
    summary = _compute_summary(numeric_vals.tolist())

    # LTTB 알고리즘 적용
    # [FullScan3x B4-S13] LTTB 결과와 스파이크 합집합 후 초과 시 스파이크를 전부 버려 "급변점 보존"이
    #   거의 항상 거짓이던 것을 예산 분할로 교정(스파이크 일부 선확보 + 남은 예산 LTTB).
    spike_candidates = _detect_spikes(numeric_vals, top_k=max(5, max_points // 10))
    spikes_detected = len(spike_candidates)
    if max_points <= 2 or spikes_detected == 0:
        all_indices = sorted(set(_lttb(timestamps, numeric_vals, max_points)))
        spikes_preserved = len([i for i in spike_candidates if i in set(all_indices)])
    else:
        k = min(spikes_detected, max(1, max_points // 4))
        spike_keep = sorted(set(spike_candidates))[:k]
        lttb_budget = max(2, max_points - len(spike_keep))
        lttb_indices = _lttb(timestamps, numeric_vals, lttb_budget)
        all_indices = sorted(set(lttb_indices) | set(spike_keep))
        if len(all_indices) > max_points:
            keep = set(spike_keep)
            for i in lttb_indices:
                if len(keep) >= max_points:
                    break
                keep.add(i)
            all_indices = sorted(keep)
        spikes_preserved = len([i for i in spike_keep if i in set(all_indices)])
    summary["spikes_detected"] = spikes_detected
    summary["spikes_preserved"] = spikes_preserved

    compressed_values = [[values[i][0], values[i][1]] for i in all_indices]

    return compressed_values, summary


def _compute_summary(values: list[float]) -> dict[str, float | None]:
    """시계열 요약 통계 계산."""
    if not values:
        return {stat: None for stat in SUMMARY_STATS}

    arr = np.array(values)
    return {
        "min": float(np.min(arr)),
        "max": float(np.max(arr)),
        "avg": float(np.mean(arr)),
        "p50": float(np.percentile(arr, 50)),
        "p95": float(np.percentile(arr, 95)),
        "p99": float(np.percentile(arr, 99)),
        "count": len(values),
    }


def _lttb(
    timestamps: np.ndarray, values: np.ndarray, target_points: int
) -> list[int]:
    """Largest Triangle Three Buckets (LTTB) downsampling.

    시각적으로 가장 의미 있는 포인트를 보존하는 다운샘플링 알고리즘.

    Args:
        timestamps: 타임스탬프 배열.
        values: 값 배열.
        target_points: 목표 포인트 수.

    Returns:
        선택된 인덱스 리스트.
    """
    n = len(values)
    if n <= target_points:
        return list(range(n))
    # [FullScan3x B4-S14] target_points<=2 ZeroDivisionError/상한위반 방지.
    if target_points <= 2:
        return [0, n - 1] if target_points == 2 else [0]

    # 첫 번째와 마지막 포인트는 항상 포함
    selected = [0]

    # 버킷 크기 계산
    bucket_size = (n - 2) / (target_points - 2)

    a_index = 0  # 이전에 선택된 포인트

    for i in range(1, target_points - 1):
        # 현재 버킷 범위
        bucket_start = int((i - 1) * bucket_size) + 1
        bucket_end = int(i * bucket_size) + 1
        bucket_end = min(bucket_end, n - 1)

        # 다음 버킷의 평균 (삼각형의 세 번째 꼭짓점)
        next_bucket_start = int(i * bucket_size) + 1
        next_bucket_end = int((i + 1) * bucket_size) + 1
        next_bucket_end = min(next_bucket_end, n)

        avg_t = np.mean(timestamps[next_bucket_start:next_bucket_end])
        avg_v = np.mean(values[next_bucket_start:next_bucket_end])

        # 현재 버킷에서 가장 큰 삼각형을 만드는 포인트 선택
        max_area = -1.0
        max_index = bucket_start

        for j in range(bucket_start, bucket_end):
            area = abs(
                (timestamps[a_index] - avg_t) * (values[j] - values[a_index])
                - (timestamps[a_index] - timestamps[j]) * (avg_v - values[a_index])
            )
            if area > max_area:
                max_area = area
                max_index = j

        selected.append(max_index)
        a_index = max_index

    selected.append(n - 1)
    return selected


def _detect_spikes(values: np.ndarray, top_k: int = 5) -> list[int]:
    """급변점(spike/drop) 탐지.

    1차 미분의 절대값이 큰 포인트를 식별합니다.

    Args:
        values: 값 배열.
        top_k: 상위 급변점 개수.

    Returns:
        급변점 인덱스 리스트.
    """
    if len(values) < 3:
        return []

    diff = np.abs(np.diff(values))
    # [FullScan3x B4-S15] diff[i]=|v[i+1]-v[i]| → 급변 직후 원본 인덱스는 i+1. off-by-one + 마지막 포인트 제외 교정.
    n = len(values)
    if len(diff) <= top_k:
        return list(range(1, n))
    spike_indices = [int(i) + 1 for i in np.argsort(diff)[-top_k:].tolist()]
    return spike_indices


# ─────────────────────────────────────────────────────────────────────
# 라벨 보존 bounded top-N 소비 경로 (SQLServer / Oracle / MySQL / PostgreSQL)
# ─────────────────────────────────────────────────────────────────────
#
# [S23-L] metrics: 는 "정규 집계 후 단일 시계열" 을 계약으로 하므로 라벨 차원
#   지표(wait_type/query_hash/sql_id/tablespace_name ...)를 담을 수 없다. 이 경로는
#   그 지표를 **라벨을 접지 않고** AI 에 돌려주되, 다음 가드를 모두 건다.
#
#     * 허용목록 전용 — 질의는 promql/{engine}_queries.yaml 의 label_metrics 에만
#       있고 호출자는 키만 고른다(자유 PromQL·사용자 식 주입 불가).
#     * 상한 — top_n 은 1..max_top_n(엔트리) 이며 모듈 하드 캡을 넘지 못한다.
#     * HA 중복 — to_canonical 로 레플리카를 먼저 접은(max) 뒤 topk 한다.
#     * 비유한값 — NaN/Inf 는 값으로 쓰지 않고 제외 사유로 보고한다(0 치환 금지).
#     * 신선도 — 원본 소스 시각으로 보며, 수집 주기에서 유도한 max_age_seconds 를
#       넘으면 값을 돌려주지 않는다(stale 을 정상으로 오판하지 않는다).
#     * truncation — 상한에 걸려 잘렸으면 truncated=true 와 전체 계열 수를 알린다.
#     * 라벨 프라이버시 — 선언된 preserve_labels + HA 신원 라벨만 통과시키고,
#       나머지는 폐기한다. 값은 길이 상한에서 절단하고 절단 사실을 표시한다.

LABEL_METRIC_ENGINES = ("sqlserver", "oracle", "mysql", "postgresql", "redis")

LABEL_ENGINE_ALIASES = {"aurora-mysql": "mysql", "aurora-postgresql": "postgresql",
                        "postgres": "postgresql", "rds-postgresql": "postgresql", "rds-mysql": "mysql",
                        "valkey": "redis", "elasticache": "redis",
                        "elasticache_redis": "redis"}

LABEL_METRIC_SECTION = "label_metrics"

LABEL_METRIC_HARD_CAP = 25

LABEL_METRIC_DEFAULT_TOP_N = 5

LABEL_METRIC_DIRECTIONS = {"top": "topk", "bottom": "bottomk"}

LABEL_VALUE_MAX_CHARS = 120

LABEL_SERIES_TOTAL_MAX = 1_000_000

LABEL_RAW_SERIES_SCAN_MAX = 500

LABEL_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

LABEL_METADATA_KEYS_MAX = 20

LABEL_SERIES_PAYLOAD_MAX_BYTES = 65_536

LABEL_MAX_AGE_SECONDS_MAX = 86_400.0

LABEL_TIMESTAMP_MIN = 1_000_000_000.0

LABEL_TIMESTAMP_MAX = 4_000_000_000.0

LABEL_KEY_DENYLIST = re.compile(
    r"(sql_text|sqltext|fulltext|query_text|statement|command_text|password|secret|"
    r"token|credential|email|login_name|client_net_address)", re.I)

LABEL_FILTER_MAX_PAIRS = 4

LABEL_FILTER_SERIES_MAX = 500

def _amp_response_error(result: Any, source: str) -> str | None:
    """AMP 응답을 fail-closed 로 본다 — status 가 success 가 아니면 result 를 쓰지 않는다.

    query_amp 은 Prometheus 의 status 를 그대로 올려주고(error 면 result 는 빈 배열이거나
    부분 응답일 수 있다), 엔드포인트 미설정 같은 로컬 실패는 error 키로 온다. 둘 중
    하나라도 있으면 남아 있는 result 데이터를 쓰거나 OK 로 끝내지 않는다.
    """
    if not isinstance(result, dict):
        return "%s: malformed AMP response (%s)" % (source, type(result).__name__)
    if result.get("error"):
        return "%s: %s" % (source, result["error"])
    status = result.get("status")
    if status != "success":
        return "%s: AMP status=%r (not success)" % (source, status)
    return None

def _label_single_value_rows(result: Any) -> tuple[list, int]:
    """_ha_single_value 에 넘기기 전에 [ts, value] 계약을 지킨 행만 남긴다.

    손상 행(비 dict, value 가 scalar/None)은 그대로 넘기면 예외가 되므로 센 뒤 버린다.
    """
    rows: list = []
    discarded = 0
    if not isinstance(result, list):
        return rows, 1 if result else 0
    for item in result:
        pair = item.get("value") if isinstance(item, dict) else None
        # [ts, value] 는 정확히 2 원소다. 길이 1 은 _ha_single_value 에서 IndexError 가
        # 되고 길이 3+ 는 계약 밖이므로 둘 다 손상으로 본다.
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            rows.append(item)
        else:
            discarded += 1
    return rows, discarded

def _label_partial_reasons(base: dict[str, Any], non_finite: int, malformed: int,
                           truncated_values: Any) -> list[str]:
    """표본을 버리거나 잘랐으면 OK 로 뭉뚱그리지 않도록 사유를 모은다.

    선언되지 않은 라벨 폐기는 설계상 상시 동작이므로 부분성 사유가 아니다.
    """
    reasons: list[str] = []
    if non_finite:
        reasons.append("non_finite_excluded")
    if malformed:
        reasons.append("malformed_samples_excluded")
    if truncated_values:
        reasons.append("label_values_truncated")
    for key in ("truncated", "response_scan_truncated", "client_bounded_dropped",
                "payload_bytes_dropped", "series_total_unverified", "series_total_invalid",
                "malformed_label_keys", "malformed_label_values",
                "dropped_label_keys_capped", "truncated_label_values_capped",
                "series_total_malformed_rows", "observed_at_malformed_rows"):
        if base.get(key):
            reasons.append(key)
    return reasons

def _label_filter_pairs(label_equals: Any, preserve: list[str]) -> dict[str, Any]:
    """라벨 등가 필터 입력을 검사한다 — 통과하면 {"pairs": {...}}, 아니면 status 를 담는다.

    선언된 preserve_labels 안의 키만 받는다. 선언 밖의 키를 조용히 무시하면 "필터가
    걸린 줄 알았는데 전건" 이 되고, 금칙 키는 이름 자체를 되돌려주지 않는다.
    """
    if not isinstance(label_equals, dict):
        return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                "error": "label_equals must be a dict of label=value pairs"}
    if len(label_equals) > LABEL_FILTER_MAX_PAIRS:
        return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                "error": "label_equals accepts at most %d pairs" % LABEL_FILTER_MAX_PAIRS}
    allowed = set(preserve)
    pairs: dict[str, str] = {}
    for key in sorted(label_equals, key=lambda k: str(k)):
        value = label_equals[key]
        if not isinstance(key, str) or not LABEL_KEY_PATTERN.match(key):
            return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                    "error": "label_equals key is not a valid label name"}
        if LABEL_KEY_DENYLIST.search(key):
            return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                    "error": "label_equals key is denied by policy"}
        if key not in allowed:
            return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                    "declared_dimensions": sorted(allowed),
                    "error": "label_equals key %r is not a declared dimension" % key}
        if isinstance(value, bool) or not isinstance(value, str):
            return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                    "error": "label_equals value for %r must be a string" % key}
        if not value or len(value) > LABEL_VALUE_MAX_CHARS or "\x00" in value:
            return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                    "error": "label_equals value for %r is empty or too long" % key}
        pairs[key] = value
    if not pairs:
        return {"status": "INVALID_LABEL_FILTER", "label_filter_applied": False,
                "error": "label_equals must contain at least one pair"}
    return {"pairs": pairs}

def _label_scope_fields(base: dict[str, Any], reasons: list[str], series_len: int,
                        bounded: int) -> None:
    """설계상 묶인 범위(top-N)와 예기치 않은 유실을 분리해 적는다 — status 는 안 바꾼다.

    기존 status/partial_reasons/truncated 의미는 그대로 둔다. 전체 계열 수를 확인하지
    못했으면 "설계상 묶임" 으로 보지 않는다 — 확인 못 한 잘림은 유실일 수 있다.
    """
    total = base.get("series_total")
    by_design: list[str] = []
    if ("truncated" in reasons and isinstance(total, int) and not isinstance(total, bool)
            and total > series_len and series_len <= bounded):
        by_design.append("truncated")
    unexpected = [r for r in reasons if r not in by_design]
    base["by_design_reasons"] = by_design
    base["unexpected_loss_reasons"] = unexpected
    base["bounded_by_design"] = bool(by_design) and not unexpected
    if unexpected:
        base["scope_completeness"] = "INCOMPLETE_UNEXPECTED"
    elif by_design:
        base["scope_completeness"] = "BOUNDED_TOP_N"
    else:
        base["scope_completeness"] = "COMPLETE_FOR_SCOPE"
    base["scope_declaration"] = {
        "kind": "TOP_N_BY_DESIGN",
        "top_n": bounded,
        "direction": base.get("direction"),
        "series_returned": series_len,
        "series_total": total,
        "label_equals": dict(base.get("label_equals") or {}),
        "dimension_keys": list(base.get("dimension_keys") or []),
        "value_unit": base.get("value_unit", ""),
    }

def _label_engine_key(engine: str) -> str:
    return LABEL_ENGINE_ALIASES.get(engine, engine)

def _label_metric_catalog(engine: str) -> dict[str, Any]:
    # Alias resolution must apply to the catalog as well as the engine gate.
    queries = _load_engine_queries(_label_engine_key(engine))
    section = queries.get(LABEL_METRIC_SECTION) or {}
    return section if isinstance(section, dict) else {}

def _bounded_top_n(entry: dict[str, Any], top_n: int | None) -> tuple[int | None, dict | None]:
    """엔트리 상한과 모듈 하드 캡 안으로만 top_n 을 받는다."""
    try:
        entry_max = int(entry.get("max_top_n") or LABEL_METRIC_DEFAULT_TOP_N)
    except (TypeError, ValueError):
        entry_max = LABEL_METRIC_DEFAULT_TOP_N
    limit = min(entry_max, LABEL_METRIC_HARD_CAP)
    if top_n is None:
        try:
            requested = int(entry.get("default_top_n") or LABEL_METRIC_DEFAULT_TOP_N)
        except (TypeError, ValueError):
            requested = LABEL_METRIC_DEFAULT_TOP_N
        return max(1, min(requested, limit)), None
    if isinstance(top_n, bool) or not isinstance(top_n, int):
        return None, {"status": "INVALID_TOP_N",
                      "error": "top_n must be an int between 1 and %d" % limit,
                      "max_top_n": limit}
    if top_n < 1 or top_n > limit:
        return None, {"status": "INVALID_TOP_N",
                      "error": "top_n %s out of range 1..%d" % (top_n, limit),
                      "max_top_n": limit, "hard_cap": LABEL_METRIC_HARD_CAP}
    return top_n, None

def _validated_max_age(value: Any, source: str) -> tuple[float | None, dict | None]:
    """신선도 허용치는 유한한 양수만 받는다(None 은 '미지정').

    bool/NaN/Inf/음수/0/문자 를 통과시키면 stale 검사가 조용히 꺼지므로 fail-closed 로
    거부한다. 0 은 "모든 값이 stale" 과 "검사 없음" 이 구분되지 않아 거부한다.
    """
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, {"status": "INVALID_MAX_AGE_SECONDS",
                      "error": "%s max_age_seconds must be a finite positive number" % source,
                      "max_age_source": source}
    limit = float(value)
    if not math.isfinite(limit) or limit <= 0 or limit > LABEL_MAX_AGE_SECONDS_MAX:
        return None, {"status": "INVALID_MAX_AGE_SECONDS",
                      "error": "%s max_age_seconds %r out of range (0, %g]"
                               % (source, value, LABEL_MAX_AGE_SECONDS_MAX),
                      "max_age_source": source}
    return limit, None

def _sanitize_labels(labels: Any, preserve: list[str]) -> dict[str, Any]:
    """선언된 라벨 + HA 신원 라벨만 남기고, 값은 상한에서 절단한다.

    labels 가 dict 가 아니면(문자열/리스트 등 손상 응답) 예외 대신 빈 라벨로 본다.
    키는 문자열 + 라벨 이름 규칙만 받는다(섞인 타입 키로 sorted 가 터지지 않게, 그리고
    미지의 키 이름을 그대로 실어 보내지 않게). 값은 str/int/float 만 받고 bool 과
    list/dict 같은 컨테이너는 str() 로 펼치지 않는다 — 중첩 자격증명 유출과
    "그럴듯한 신원" 위조를 막는다.
    """
    if not isinstance(labels, dict):
        return {"labels": {}, "dropped_label_keys": [], "truncated_label_values": [],
                "malformed_labels": True, "malformed_label_keys": 0,
                "malformed_label_values": 0}
    allowed = set(preserve) | set(HA_IDENTITY_LABELS)
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    truncated: list[str] = []
    bad_keys = 0
    bad_values = 0
    usable: list[str] = []
    for raw_key in labels:
        if isinstance(raw_key, str) and LABEL_KEY_PATTERN.match(raw_key):
            usable.append(raw_key)
        else:
            bad_keys += 1
    for key in sorted(usable):
        value = labels[key]
        if key not in allowed or LABEL_KEY_DENYLIST.search(key):
            dropped.append(key)
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            # 컨테이너/불리언은 라벨 값이 아니다 — 문자열화하지 않고 버린다.
            bad_values += 1
            continue
        text = str(value)
        if len(text) > LABEL_VALUE_MAX_CHARS:
            text = text[:LABEL_VALUE_MAX_CHARS]
            truncated.append(key)
        kept[key] = text
    return {"labels": kept, "dropped_label_keys": dropped,
            "truncated_label_values": truncated, "malformed_labels": False,
            "malformed_label_keys": bad_keys, "malformed_label_values": bad_values}

def get_engine_label_metrics(
    engine: str,
    instance: str,
    metric: str,
    top_n: int | None = None,
    amp_endpoint: str | None = None,
    region: str | None = None,
    account_id: str | None = None,
    region_label: str | None = None,
    max_age_seconds: float | None = None,
    direction: Literal["top", "bottom"] | None = None,
    label_equals: dict[str, str] | None = None,
) -> dict[str, Any]:
    """라벨 차원이 있는 Custom 지표를 상한 있는 top-N 으로 조회합니다(읽기 전용).

    단일 값으로 접으면 의미가 사라지는 지표(wait_type/query_hash/sql_id/
    tablespace_name 등)를 라벨째로 돌려줍니다. 질의는 promql/{engine}_queries.yaml
    의 label_metrics 허용목록에만 있고, 호출자는 키만 고릅니다.

    Args:
        engine: sqlserver / oracle / mysql / postgresql / redis (valkey, elasticache aliases)
            (aurora-mysql·aurora-postgresql 별칭 허용).
        instance: 인스턴스 식별자(PromQL label).
        metric: label_metrics 허용목록의 키.
        top_n: 반환 계열 수(1..엔트리 max_top_n, 미지정 시 엔트리 기본값).
        amp_endpoint: AMP 엔드포인트(None 이면 config).
        region: 서명 리전.
        account_id: 공유 워크스페이스 계정 한정.
        region_label: 공유 워크스페이스 리전 라벨 한정.
        max_age_seconds: 신선도 허용치(None 이면 엔트리 값 → ha_canonical 기본값).
        direction: top(기본, 큰 값) 또는 bottom(작은 값). 엔트리 선언을 덮어쓴다.

    Returns:
        status(OK|NO_DATA|...)와 series[{labels, value}], series_total, truncated,
        observed_at/age_seconds, 폐기/절단된 라벨 정보, 실제 질의와 canonical 변환 정보.
    """
    engine_key = _label_engine_key(engine)
    if engine_key not in LABEL_METRIC_ENGINES:
        return {"status": "UNSUPPORTED_ENGINE",
                "error": "label metrics are wired for %s only" % ", ".join(LABEL_METRIC_ENGINES),
                "engine": engine}
    catalog = _label_metric_catalog(engine)
    if not catalog:
        return {"status": "UNSUPPORTED_ENGINE",
                "error": "promql/%s_queries.yaml has no '%s' section"
                         % (engine_key, LABEL_METRIC_SECTION),
                "engine": engine}
    entry = catalog.get(metric)
    if not isinstance(entry, dict):
        return {"status": "UNKNOWN_LABEL_METRIC",
                "error": "metric '%s' is not in the %s allowlist" % (metric, LABEL_METRIC_SECTION),
                "engine": engine, "available_metrics": sorted(catalog)}
    bounded, err = _bounded_top_n(entry, top_n)
    if err:
        return {**err, "engine": engine, "metric": metric}
    mode = (direction or entry.get("direction") or "top")
    aggregator = LABEL_METRIC_DIRECTIONS.get(mode)
    if aggregator is None:
        return {"status": "INVALID_DIRECTION",
                "error": "direction must be one of %s" % ", ".join(sorted(LABEL_METRIC_DIRECTIONS)),
                "engine": engine, "metric": metric, "direction": mode}

    requested_max_age, err = _validated_max_age(max_age_seconds, "argument")
    if err:
        # AMP 를 호출하기 전에 거부한다 — 잘못된 허용치로 stale 을 정상처럼 돌려주지 않는다.
        return {**err, "engine": engine, "metric": metric}

    preserve = [str(x) for x in (entry.get("preserve_labels") or [])]
    cfg = load_ha_canonical_config()
    rendered = render_query_template(str(entry.get("query") or ""), instance)
    try:
        canonical_expr, info = to_canonical(
            rendered, canonical_config=cfg, account_id=account_id,
            region_label=region_label, scope_aggregations=True)
    except ValueError as e:
        return {"status": "ERROR", "engine": engine, "metric": metric,
                "error": "PromQL transform failed: %s" % e, "query": rendered}

    filter_pairs: dict[str, str] = {}
    if label_equals is not None:
        checked = _label_filter_pairs(label_equals, preserve)
        if "status" in checked:
            return {**checked, "engine": engine, "metric": metric}
        filter_pairs = checked["pairs"]

    if filter_pairs:
        # 필터는 top-N 선택보다 먼저 적용해야 한다 — 서버에서 topk 를 먼저 걸면 대상이
        # 상위 집합 밖일 때 조용히 비어 보인다. 선택은 전부 읽은 뒤 클라이언트에서 한다.
        promql = canonical_expr
    else:
        promql = "%s(%d, %s)" % (aggregator, bounded, canonical_expr)
    base: dict[str, Any] = {
        "engine": engine, "engine_key": engine_key, "instance": instance, "metric": metric,
        "top_n": bounded, "direction": mode,
        "preserve_labels": preserve,
        "unit": entry.get("unit", ""), "description": entry.get("description", ""),
        "metric_type": entry.get("metric_type", ""),
        "source_definition": entry.get("source_definition", ""),
        "scrape_interval_seconds": entry.get("scrape_interval_seconds"),
        "query": promql, "canonical": info,
        "free_promql_allowed": False,
        # provenance 는 별칭으로도 정확한 이름을 남긴다 — 소비 측이 질의문/표본 수를
        # 추측하지 않도록 "무엇을 어떤 식으로 읽었는지" 를 그대로 싣는다.
        "promql_expr": promql,
        "dimension_keys": preserve,
        "value_unit": entry.get("unit", ""),
        "label_equals": dict(filter_pairs),
        "label_filter_applied": bool(filter_pairs),
    }
    if filter_pairs:
        base["label_filter_mode"] = "client_side_exact_match_after_full_read"
        base["label_filter_cost_note"] = (
            "라벨 필터는 서버 비용을 줄이지 않는다 — 전체 계열을 읽은 뒤 거르므로 topk "
            "질의보다 비싸질 수 있다. 상한 초과 라벨 값은 절단되어 일치하지 않을 수 있다.")

    prefetched_count_result = None
    if filter_pairs:
        # 전부 읽기 전에 폭을 먼저 확인한다 — 폭을 모르면 읽지 않는다(fail-closed).
        prefetched_count_result = query_amp(promql="count(%s)" % canonical_expr,
                                            amp_endpoint=amp_endpoint, region=region)
        width_err = _amp_response_error(prefetched_count_result, "series count query")
        if width_err:
            return {**base, "status": "NO_DATA", "series": [],
                    "reason": "series_width_unverified",
                    "series_total_unverified": width_err}
        width_rows, width_discarded = _label_single_value_rows(
            prefetched_count_result.get("result") or [])
        width, _width_ts, width_status = _ha_single_value(width_rows)
        if (width is None or width < 0 or width != int(width)
                or width > LABEL_SERIES_TOTAL_MAX):
            detail = width_status if width is None else repr(width)
            if width_discarded:
                detail = "%s (+%d malformed rows)" % (detail, width_discarded)
            return {**base, "status": "NO_DATA", "series": [],
                    "reason": "series_width_unverified",
                    "series_total_unverified": "series count query: %s" % detail}
        if int(width) > LABEL_FILTER_SERIES_MAX:
            return {**base, "status": "LABEL_FILTER_TOO_BROAD", "series": [],
                    "series_total": int(width),
                    "series_width_limit": LABEL_FILTER_SERIES_MAX,
                    "reason": "label_filter_requires_full_series_read",
                    "error": ("라벨 필터는 전체 계열을 읽은 뒤 거른다 — 계열 %d 개는 상한 "
                              "%d 를 넘는다. 필터 없이 top-N 으로 조회하거나 instance 로 "
                              "좁힌다." % (int(width), LABEL_FILTER_SERIES_MAX))}

    result = query_amp(promql=promql, amp_endpoint=amp_endpoint, region=region)
    result_err = _amp_response_error(result, "value query")
    if result_err:
        return {**base, "status": "ERROR", "series": [], "error": result_err}

    raw_series = result.get("result") or []
    if not isinstance(raw_series, list):
        return {**base, "status": "ERROR", "series": [],
                "error": "value query: malformed result type (%s)" % type(raw_series).__name__}
    base["raw_series_returned"] = len(raw_series)
    # 서버가 topk 상한을 지켰다고 가정하지 않는다 — 훑는 양도 클라이언트에서 묶는다.
    scanned = raw_series[:LABEL_RAW_SERIES_SCAN_MAX]
    base["series_scanned"] = len(scanned)
    if len(raw_series) > len(scanned):
        base["response_scan_truncated"] = len(raw_series) - len(scanned)
    series: list[dict[str, Any]] = []
    dropped_keys: set[str] = set()
    truncated_values: set[str] = set()
    non_finite = 0
    malformed = 0
    bad_label_keys = 0
    bad_label_values = 0
    filter_excluded = 0
    for item in scanned:
        if not isinstance(item, dict):
            malformed += 1
            continue
        pair = item.get("value")
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            # value 가 scalar/None 이거나 [ts, value] 2 원소가 아니면 계약이 깨진 응답이다.
            malformed += 1
            continue
        value = _finite_or_none(pair[1])
        if value is None:
            # NaN/Inf/빈 값은 크기 비교에 쓸 수 없다 — 0 으로 바꾸지 않고 제외한다.
            non_finite += 1
            continue
        clean = _sanitize_labels(item.get("metric"), preserve)
        if clean.get("malformed_labels"):
            malformed += 1
            continue
        if filter_pairs:
            labels_now = clean["labels"]
            if any(labels_now.get(k) != v for k, v in filter_pairs.items()):
                # 라벨이 없으면 일치가 아니다(fail-closed). 의도한 선택이므로 부분성 사유가
                # 아니다 — 센 수만 남긴다.
                filter_excluded += 1
                continue
        bad_label_keys += clean["malformed_label_keys"]
        bad_label_values += clean["malformed_label_values"]
        dropped_keys.update(clean["dropped_label_keys"])
        truncated_values.update(clean["truncated_label_values"])
        series.append({"labels": clean["labels"], "value": value})
    if filter_pairs:
        base["label_filter_excluded"] = filter_excluded
    series.sort(key=lambda s: s["value"], reverse=(mode == "top"))
    # 요청 상한은 응답이 뭘 주든 클라이언트에서도 지킨다.
    if len(series) > bounded:
        base["client_bounded_dropped"] = len(series) - bounded
        series = series[:bounded]
    # 라벨 길이 상한과 별개로 payload 바이트도 묶는다(라벨 수가 늘어나는 경우).
    dropped_for_bytes = 0
    while series and len(json.dumps(series, ensure_ascii=False).encode("utf-8")) >             LABEL_SERIES_PAYLOAD_MAX_BYTES:
        series.pop()
        dropped_for_bytes += 1
    if dropped_for_bytes:
        base["payload_bytes_dropped"] = dropped_for_bytes
    base["series_payload_bytes"] = len(json.dumps(series, ensure_ascii=False).encode("utf-8"))
    # 상한은 series 배열에만 걸린다 — 질의문/주석 등 고정 필드는 포함하지 않는다.
    base["payload_bytes_cap_scope"] = "series_only"

    # 폐기/절단 키 메타데이터도 묶는다 — series 바이트 상한은 이 메타데이터를 덮지 않으므로
    # 이름 목록을 상한까지만 싣고 나머지는 센 수로만 알린다.
    dropped_sorted = sorted(dropped_keys)
    truncated_sorted = sorted(truncated_values)
    base.update({
        "dropped_label_keys": dropped_sorted[:LABEL_METADATA_KEYS_MAX],
        "dropped_label_keys_total": len(dropped_sorted),
        "truncated_label_values": truncated_sorted[:LABEL_METADATA_KEYS_MAX],
        "truncated_label_values_total": len(truncated_sorted),
        "non_finite_excluded": non_finite,
        "malformed_samples_excluded": malformed,
        "malformed_label_keys": bad_label_keys,
        "malformed_label_values": bad_label_values,
    })
    if len(dropped_sorted) > LABEL_METADATA_KEYS_MAX:
        base["dropped_label_keys_capped"] = len(dropped_sorted) - LABEL_METADATA_KEYS_MAX
    if len(truncated_sorted) > LABEL_METADATA_KEYS_MAX:
        base["truncated_label_values_capped"] = (
            len(truncated_sorted) - LABEL_METADATA_KEYS_MAX)

    # 전체 계열 수 — 상한에 걸려 잘렸는지 조용히 숨기지 않는다.
    # 필터 경로에서 이미 폭을 읽었으면 같은 질의를 두 번 던지지 않는다.
    count_result = prefetched_count_result if prefetched_count_result is not None else query_amp(
        promql="count(%s)" % canonical_expr, amp_endpoint=amp_endpoint, region=region)
    count_err = _amp_response_error(count_result, "series count query")
    if count_err:
        # 전체 계열 수를 확인하지 못했다 — 실패한 응답의 잔여 데이터를 쓰지 않고
        # "미확인" 으로 남긴다(truncated 는 아래에서 보수적으로 켜진다).
        base["series_total_unverified"] = count_err
        total = None
    else:
        count_rows, count_discarded = _label_single_value_rows(count_result.get("result") or [])
        if count_discarded:
            base["series_total_malformed_rows"] = count_discarded
        total, _eval_ts, count_status = _ha_single_value(count_rows)
        if total is None:
            # 0 건/AMBIGUOUS/NaN 도 "확인 못 함" 이다 — 사유 없이 넘어가면 최종 OK 로
            # 보일 수 있으므로 모든 경우를 미확인으로 남긴다.
            detail = count_status if not count_discarded else (
                "%s (+%d malformed rows)" % (count_status, count_discarded))
            base["series_total_unverified"] = "series count query: %s" % detail
    # count() 는 비음 정수여야 한다. 분수/음수/과대값은 손상이므로 "미확인" 으로 강등하고
    # (truncated 는 보수적으로 켜진다) 사유를 남긴다 — int() 로 조용히 깎지 않는다.
    series_total = None
    if total is not None:
        if total < 0 or total != int(total) or total > LABEL_SERIES_TOTAL_MAX:
            base["series_total_invalid"] = repr(total)
        else:
            series_total = int(total)
    base["series_total"] = series_total
    base["series_total_query"] = "count(%s)" % canonical_expr
    base["series_count_expr"] = base["series_total_query"]
    base["truncated"] = bool(
        (series_total is not None and series_total > len(series))
        # 전체 계열 수를 못 읽었는데 상한만큼 찼으면 잘렸을 수 있다고 본다(보수적).
        or (series_total is None and len(series) >= bounded))
    if base["truncated"]:
        base["truncation_note"] = (
            "상한 top_n=%d 로 잘렸다 — 전체 계열 %s 건. 상위 집합만으로 '그 외는 정상' 이라고 "
            "판단하지 않는다." % (bounded, series_total if series_total is not None else "미확인"))

    if not series:
        if base.get("payload_bytes_dropped"):
            reason = "payload_bytes_exhausted"
        elif non_finite:
            reason = "all_values_non_finite"
        elif malformed:
            reason = "all_samples_malformed"
        else:
            reason = "empty_result"
        return {**base, "status": "NO_DATA", "series": [], "reason": reason,
                "partial": True,
                "partial_reasons": _label_partial_reasons(base, non_finite, malformed,
                                                          truncated_values)}

    # 신선도는 평가 시각이 아니라 원본 소스 시각으로 본다(값과 동일한 생존 조건).
    observed_query = build_observed_at_query(info, instance, account_id, region_label)
    base["observed_at_query"] = observed_query
    base["source_timestamp_expr"] = observed_query
    if observed_query is None:
        if info.get("leaves"):
            return {**base, "status": "NO_DATA", "series": [],
                    "reason": "no_source_timestamp_query"}
        early = _label_partial_reasons(base, non_finite, malformed, truncated_values)
        _label_scope_fields(base, early, len(series), bounded)
        return {**base, "status": "PARTIAL" if early else "OK", "series": series,
                "partial": bool(early), "partial_reasons": early,
                "source_proof": "not_applicable_no_exporter_leaf"}
    ts_result = query_amp(promql=observed_query, amp_endpoint=amp_endpoint, region=region)
    ts_err = _amp_response_error(ts_result, "source timestamp query")
    if ts_err:
        return {**base, "status": "ERROR", "series": [], "error": ts_err}
    ts_rows, ts_discarded = _label_single_value_rows(ts_result.get("result") or [])
    if ts_discarded:
        base["observed_at_malformed_rows"] = ts_discarded
    observed, eval_ts, ts_status = _ha_single_value(ts_rows)
    if observed is not None and not (LABEL_TIMESTAMP_MIN <= observed <= LABEL_TIMESTAMP_MAX):
        # 0/음수/과대 epoch 는 소스 시각이 아니다(fromtimestamp 범위 예외도 여기서 막는다).
        base["observed_at_raw"] = observed
        observed = None
        ts_status = "IMPLAUSIBLE"
    base["observed_at"] = observed
    if observed is None:
        reason = {"AMBIGUOUS": "ambiguous_source_timestamp",
                  "IMPLAUSIBLE": "implausible_source_timestamp"}.get(
                      ts_status, "unverifiable_source_timestamp")
        return {**base, "status": "NO_DATA", "series": [], "reason": reason}
    try:
        base["observed_at_iso"] = datetime.fromtimestamp(observed, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        base["observed_at_iso"] = None

    limit = requested_max_age
    if limit is None:
        limit, entry_err = _validated_max_age(entry.get("max_age_seconds"), "entry")
        if entry_err:
            # 엔트리 선언이 손상됐으면 검사를 끄지 않고 공용 기본값으로 좁힌다.
            base["max_age_fallback_reason"] = entry_err["error"]
    if limit is None:
        limit, _cfg_err = _validated_max_age(
            cfg.get("max_age_seconds", HA_DEFAULT_MAX_AGE_SECONDS), "canonical_config")
    if limit is None:
        limit = float(HA_DEFAULT_MAX_AGE_SECONDS)
    # 평가 시각도 유한해야 한다 — NaN 이면 모든 비교가 False 가 되어 stale 검사가 꺼진다.
    reference = _finite_or_none(eval_ts)
    if reference is None or not (LABEL_TIMESTAMP_MIN <= reference <= LABEL_TIMESTAMP_MAX):
        if eval_ts is not None:
            base["eval_timestamp_rejected"] = repr(eval_ts)
        reference = datetime.now(timezone.utc).timestamp()
    base["reference_time"] = reference
    base["age_seconds"] = reference - observed
    base["max_age_seconds"] = float(limit)
    if observed > reference + HA_FUTURE_TOLERANCE_SECONDS:
        return {**base, "status": "NO_DATA", "series": [],
                "reason": "source_timestamp_in_future"}
    if (reference - observed) > float(limit):
        return {**base, "status": "NO_DATA", "series": [],
                "reason": "stale_source_timestamp"}
    partial_reasons = _label_partial_reasons(base, non_finite, malformed, truncated_values)
    base["partial"] = bool(partial_reasons)
    base["partial_reasons"] = partial_reasons
    _label_scope_fields(base, partial_reasons, len(series), bounded)
    return {**base, "status": "PARTIAL" if partial_reasons else "OK", "series": series}
