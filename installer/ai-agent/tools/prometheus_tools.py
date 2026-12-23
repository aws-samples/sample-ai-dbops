"""
Prometheus/AMP (Amazon Managed Prometheus) Tools.

엔진 내부 메트릭 수집: InnoDB, pg_stat, Wait Stats, Memory Clerks.
SigV4 인증으로 AMP 워크스페이스에 PromQL 쿼리 실행.
시계열 데이터 압축 (LTTB 알고리즘, MAX_DATAPOINTS = 50).
"""

from __future__ import annotations

import json
import math
import re
from urllib.parse import quote, urlencode
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
    # aurora-postgresql → postgresql_queries.yaml
    for candidate in [
        PROMQL_DIR / f"{engine.replace('aurora-', '')}_queries.yaml",
        query_file,
    ]:
        if candidate.exists():
            with open(candidate, encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
    return {}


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
    # SigV4 uses RFC 3986 encoding. Spaces must be %20, not form-encoded '+'.
    url_to_sign = f"{url}?{urlencode(params, quote_via=quote)}" if params else url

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
) -> dict[str, Any]:
    """AMP에 PromQL 즉시(instant) 쿼리를 실행합니다.

    Args:
        promql: PromQL 쿼리 문자열.
        amp_endpoint: AMP 워크스페이스 엔드포인트 URL.
                      None이면 config에서 로드.
        region: AWS 리전. None이면 config에서 로드.

    Returns:
        PromQL 쿼리 결과 (status, resultType, result).
    """
    config = _load_config()
    amp_cfg = config.get("amp", {})

    endpoint = amp_endpoint or amp_cfg.get("endpoint", "")
    region = region or amp_cfg.get("region", "ap-northeast-2")

    if not endpoint:
        return {"error": "AMP endpoint not configured. Set in prometheus_config.yaml"}

    url = f"{endpoint}/api/v1/query"
    params = {"query": promql}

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
    amp_cfg = config.get("amp", {})
    compression_cfg = config.get("compression", {})

    endpoint = amp_endpoint or amp_cfg.get("endpoint", "")
    region = region or amp_cfg.get("region", "ap-northeast-2")
    max_points = compression_cfg.get("max_datapoints_for_llm", MAX_DATAPOINTS_FOR_LLM)

    if not endpoint:
        return {"error": "AMP endpoint not configured. Set in prometheus_config.yaml"}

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
    # [FullScan3x B4-S13] 과거엔 LTTB 결과(정확히 max_points개)와 스파이크 인덱스를 합집합한 뒤,
    #   max_points 초과 시 스파이크를 '전부' 버려(LTTB-only 복귀) docstring 의 "급변점 보존" 보장이
    #   거의 항상 거짓이었다. 예산 분할로 교정: 스파이크를 먼저 일부 확보하고 남은 예산을 LTTB 에 준다.
    spike_candidates = _detect_spikes(numeric_vals, top_k=max(5, max_points // 10))
    spikes_detected = len(spike_candidates)
    if max_points <= 2 or spikes_detected == 0:
        # 예산이 너무 작거나 스파이크가 없으면 LTTB 단독.
        all_indices = sorted(set(_lttb(timestamps, numeric_vals, max_points)))
        spikes_preserved = len([i for i in spike_candidates if i in set(all_indices)])
    else:
        k = min(spikes_detected, max(1, max_points // 4))   # 스파이크 예산(최대 1/4)
        spike_keep = sorted(set(spike_candidates))[:k]
        lttb_budget = max(2, max_points - len(spike_keep))
        lttb_indices = _lttb(timestamps, numeric_vals, lttb_budget)
        all_indices = sorted(set(lttb_indices) | set(spike_keep))
        # 합쳐서 max_points 를 넘으면 LTTB 쪽에서만 덜어내 스파이크는 보존.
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
    # [FullScan3x B4-S14] target_points<=2 는 bucket_size 분모 0(ZeroDivisionError) 또는 상한 위반을 낳는다.
    #   설정값(MAX_DATAPOINTS_FOR_LLM) 변경만으로 전 쿼리가 깨지지 않도록 진입부에서 안전 반환.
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
    # [FullScan3x B4-S15] diff[i]=|v[i+1]-v[i]| 이므로 급변 '직후' 지점은 원본 인덱스 i+1 이다.
    #   과거엔 argsort 결과(=diff 인덱스)를 그대로 반환해 한 칸 어긋났고, 짧은 입력 분기가 range(len(diff))
    #   라 마지막 원본 인덱스(n-1)를 영구 제외했다. +1 변환 + 짧은 입력은 range(1, n) 로 교정.
    n = len(values)
    if len(diff) <= top_k:
        return list(range(1, n))
    spike_indices = [int(i) + 1 for i in np.argsort(diff)[-top_k:].tolist()]
    return spike_indices
