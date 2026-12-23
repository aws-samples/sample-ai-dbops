"""
노출 도구 정책, 호출 인자 규칙, 도구 결과 후처리 (표준 라이브러리만 사용, AWS·MCP SDK import 없음).

  - 상위 패키지(awslabs.cloudwatch-applicationsignals-mcp-server 0.2.1)의 도구 38개를
    "노출"과 "제거"로 이름 단위로 모두 분류한다. 분류에 없는 이름이 하나라도 있으면
    시작을 거부한다 (fail-closed). 상위 패키지를 올렸을 때 새 도구가 조용히 노출되지 않는다.
  - 도구 설명은 이 파일의 DESCRIPTIONS 를 쓴다. 상위 설명은 여기서 제거한 도구를 부르라고 하거나
    와일드카드를 권하므로 쓰지 않는다. 입력 스키마는 상위 그대로다.
  - 환경 결속(Scope): 모든 도구는 APPSIGNALS_ALLOWED_ENVIRONMENTS 에 적힌 Application Signals 환경의
    서비스·SLO·trace 만 다룬다. 실행 역할의 읽기 권한은 리소스 단위로 좁힐 수 없어 여기서 막는다.
    위반은 상위 도구와 AWS 데이터 호출 전에 실패로 돌려준다.
  - 제어 요청 제외: 서비스의 제어 API(APPSIGNALS_EXCLUDED_OPERATION_PATHS, 기본 /chaos — 장애 주입 스위치)로 간
    요청은 조사 근거가 아니다. 오퍼레이션 목록, trace 목록, trace 상세, 감사 대상·결과에서 빼고, 그래도 남은
    언급은 결과를 내보내기 직전에 가린다 (operation_filter.py).
  - 감사 도구는 시간 범위를 반드시 받는다. 상위 코드는 값이 없거나 해석하지 못하면 조용히 최근 24시간으로 바꾼다.
  - 도구 결과를 텍스트로 통일하고 계정 ID·사용자 이름·DB 엔드포인트·사설 주소를 가린 뒤(redact)
    상한(MAX_RESULT_CHARS, 기본 12,000자)을 넘으면 자른 사실을 표시한다.
  - 상위 도구는 실패를 예외가 아닌 "Error: ..." 문자열로 돌려준다. 그대로 두면 성공으로 집계되므로
    실패 문자열을 예외로 바꿔 MCP 결과가 isError=true 가 되게 하고, 문구를 고정 표식
    (APPSIGNALS_TOOL_ERROR)으로 시작한다. isError 가 호출자까지 전달되지 않아도 실패를 가려낼 수 있다.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import operation_filter
import trace_finder

log = logging.getLogger("appsignals-mcp")

UPSTREAM_DISTRIBUTION = "awslabs.cloudwatch-applicationsignals-mcp-server"
UPSTREAM_VERSION = "0.2.1"

# 도구 결과 크기 상한. 결과 전체가 매 턴 모델 입력에 다시 들어간다 (선례: gateway/src/handler.py 12,000자)
DEFAULT_MAX_RESULT_CHARS = 12000
DEFAULT_TOOL_TIMEOUT_SECONDS = 120.0

# 실패 결과의 고정 표식. 워크플로(reasoning.py)와 콘솔이 이 문자열로 실패 호출을 근거에서 뺀다
MARKER = "APPSIGNALS_TOOL_ERROR"
FAILURE_PREFIX = MARKER + ": "

# 런타임 환경변수 (template.yaml 의 EnvironmentVariables)
ENV_ALLOWED_ENVIRONMENTS = "APPSIGNALS_ALLOWED_ENVIRONMENTS"
ENV_ACCOUNT_ID = "APPSIGNALS_ACCOUNT_ID"
ENV_EXCLUDED_OPERATION_PATHS = operation_filter.ENV_EXCLUDED_OPERATION_PATHS

# ───────────────────────────── 노출 (읽기 전용, 서비스 장애 조사용) ─────────────────────────────
# 값은 그 도구의 상위 함수가 호출할 수 있는 AWS API (0.2.1 소스 + botocore 호출 기록으로 확인) 와 그 도구의
# 환경 결속(Scope)이 하는 조회 (ListServices, ListServiceLevelObjectives, BatchGetTraces) — template.yaml 의
# 실행 역할과 맞춘다 (tests/test_template.py 가 대조). 와일드카드를 거부하므로 상위 함수의 와일드카드 전개
# 경로(audit_* 의 ListServices / ListServiceOperations)는 실제로는 타지 않는다.
EXPOSED_UPSTREAM_TOOLS: dict[str, tuple[str, ...]] = {
    "list_monitored_services": ("application-signals:ListServices",),
    # ListServiceDependents / GetCanaryRuns: 감사 뒤에 서비스에 연결된 Synthetics canary 상태를 덧붙인다
    "audit_services": ("application-signals:ListAuditFindings", "application-signals:ListServices",
                       "application-signals:ListServiceDependents", "synthetics:GetCanaryRuns"),
    "audit_service_operations": ("application-signals:ListAuditFindings", "application-signals:ListServices",
                                 "application-signals:ListServiceOperations"),
    "audit_slos": ("application-signals:ListAuditFindings", "application-signals:ListServiceLevelObjectives",
                   "application-signals:ListServices"),
    "query_service_metrics": ("application-signals:ListServices", "application-signals:GetService",
                              "cloudwatch:GetMetricStatistics"),
    # service_name 을 주면 Application Signals 경로 (오퍼레이션별 RED 지표). 로그 경로는 권한이 없어 오류가 된다
    "get_endpoint_performance": ("application-signals:ListServices", "application-signals:ListServiceOperations",
                                 "cloudwatch:GetMetricStatistics"),
    "list_slos": ("application-signals:ListServiceLevelObjectives", "application-signals:ListServices"),
    "get_slo": ("application-signals:GetServiceLevelObjective", "application-signals:ListServiceLevelObjectives",
                "application-signals:ListServices"),
    "get_group_dependencies": ("application-signals:ListServices", "application-signals:ListServiceDependencies",
                               "application-signals:GetService"),
    "list_change_events": ("application-signals:ListEntityEvents", "application-signals:ListServiceStates",
                           "application-signals:ListServices"),
    "get_xray_trace": ("xray:BatchGetTraces",),
}

# 이름은 상위 도구와 같지만 상위 함수를 부르지 않고 이 래퍼가 직접 답하는 도구.
# 상위 list_monitored_services 는 계정 전체를 글로 출력해 허용 환경으로 걸러낼 수 없다
WRAPPER_SERVED_TOOLS = ("list_monitored_services",)

# 이 래퍼가 추가하는 보조 도구 (trace_finder.py). 상위 0.2.1 에는 trace id 를 찾는 도구가 없다.
HELPER_TOOL = "find_traces"
HELPER_TOOL_ACTIONS = ("xray:GetTraceSummaries",)

# 노출 도구가 직접 호출하지는 않는 읽기 액션. ListAuditFindings 의 slo/metric 감사가 호출자 권한으로 읽을
# 가능성에 대비해 실행 역할에 둔다 (계측된 서비스와 SLO 가 생긴 뒤 필요 여부를 확인할 대상)
AUDIT_SUPPORTING_ACTIONS = ("application-signals:BatchGetServiceLevelObjectiveBudgetReport",
                            "cloudwatch:GetMetricData", "cloudwatch:ListMetrics")

# 런타임 자체 로그 쓰기 (자기 로그 그룹 한정). 실행 역할의 유일한 쓰기 액션
OWN_LOG_ACTIONS = ("logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams")


def role_actions() -> set[str]:
    """실행 역할(template.yaml 의 McpRole)이 가져야 하는 액션 전체. 이보다 많아도 적어도 안 된다."""
    actions = {action for acts in EXPOSED_UPSTREAM_TOOLS.values() for action in acts}
    return actions | set(HELPER_TOOL_ACTIONS) | set(AUDIT_SUPPORTING_ACTIONS) | set(OWN_LOG_ACTIONS)


# ───────────────────────────── 제거 (이름 → 사유) ─────────────────────────────
_WRITE = "쓰기 도구 (Application Signals 계측 설정을 생성/삭제)"
_DI = "dynamic instrumentation 조회 — 이 환경에서 쓰지 않는 기능이고 쓰기 도구와 짝을 이룸"
_TXN = "Transaction Search 필요 (계정의 trace destination 이 XRay 라 동작하지 않음)"
_SE = "ServiceEvents 로그 그룹/PromQL 데이터를 읽는다 (이 환경에 없음, logs 권한이 추가로 필요)"
_CANARY = "Synthetics canary 전용 (s3/iam/lambda/logs 읽기 권한이 추가로 필요, canary 없음)"
_GROUP = "그룹 단위 요약 — audit_services / list_change_events / get_group_dependencies 로 대체"

REMOVED_UPSTREAM_TOOLS: dict[str, str] = {
    # 쓰기
    "create_instrumentation": _WRITE,
    "delete_instrumentation": _WRITE,
    "batch_delete_instrumentations_by_scope": _WRITE,
    "batch_delete_instrumentations_by_arns": _WRITE,
    # dynamic instrumentation 조회
    "list_instrumentations": _DI,
    "get_instrumentation": _DI,
    "get_instrumentation_configuration_status": _DI,
    "check_instrumentation_status": _DI,
    "search_snapshots_for_status_event": _DI,
    "get_sample_snapshot_for_breakpoint": _DI,
    # 이 계정에서 동작하지 않음
    "search_transaction_spans": _TXN,
    "get_service_health_overview": _SE,
    "get_recent_incidents": _SE,
    "get_incident_root_cause": _SE,
    "list_monitored_functions": _SE,
    "get_function_metrics": _SE,
    "search_functions_by_name": _SE,
    "find_deployment": _SE,
    # 조사 범위 밖
    "analyze_canary_failures": _CANARY,
    "list_canaries": _CANARY,
    "query_rum_events": "CloudWatch RUM 전용 (rum/logs 권한 필요, app monitor 없음)",
    "get_enablement_guide": "계측 안내문 생성 — 장애 조사 도구가 아님",
    "list_slis": "상위 설명이 legacy 로 표시, 서비스마다 API 를 반복 호출 — audit_slos / audit_services 로 대체",
    "list_group_services": _GROUP,
    "audit_group_health": _GROUP,
    "get_group_changes": _GROUP,
    "list_grouping_attribute_definitions": _GROUP,
}


class ToolInventoryError(RuntimeError):
    """상위 패키지의 도구 목록이 이 파일의 분류와 다르다. 서버를 시작하지 않는다."""


def plan_removals(upstream_names: Iterable[str]) -> list[str]:
    """상위 도구 이름이 분류와 정확히 같을 때만 제거할 이름 목록을 돌려준다.

    분류에 없는 이름(상위에 새로 생긴 도구)이나 사라진 이름이 있으면 ToolInventoryError.
    """
    names = list(upstream_names)
    found = set(names)
    exposed, removed = set(EXPOSED_UPSTREAM_TOOLS), set(REMOVED_UPSTREAM_TOOLS)
    if len(names) != len(found):
        raise ToolInventoryError("duplicate tool names in the upstream server")
    if exposed & removed:
        raise ToolInventoryError(f"tools classified twice: {sorted(exposed & removed)}")
    if HELPER_TOOL in found:
        raise ToolInventoryError(f"upstream now registers a tool named {HELPER_TOOL!r}; rename the helper")
    unknown, missing = found - exposed - removed, (exposed | removed) - found
    if unknown or missing:
        raise ToolInventoryError(
            f"upstream tool inventory differs from the pinned {UPSTREAM_VERSION} classification: "
            f"unclassified={sorted(unknown)} missing={sorted(missing)}. "
            "Classify every tool in tool_policy.py before deploying.")
    return sorted(removed)


def expected_tool_names() -> list[str]:
    """이 서버가 최종적으로 내보내야 하는 도구 이름 (정렬)."""
    return sorted([*EXPOSED_UPSTREAM_TOOLS, HELPER_TOOL])


# ───────────────────────────── 도구 설명 ─────────────────────────────
# 도구마다 800자 이하, 영어. 인자, 시간 형식, 돌려주는 것, 한계를 적는다. 제거한 도구 이름은 쓰지 않는다.
# 12개 정의 전체(tools/list)가 24,000바이트를 넘지 않게 한다 (tests/test_server.py). 큰따옴표는 JSON 에서
# 이스케이프되어 길어지므로 예시에는 작은따옴표를 쓴다 (도구는 JSON 문자열 인자를 큰따옴표로 받아야 한다).
MAX_DESCRIPTION_CHARS = 800
MAX_DEFINITIONS_BYTES = 24000
_TIME = "UTC as ISO-8601 ('2026-01-01T10:00:00Z'), 'YYYY-MM-DD HH:MM:SS' or unix seconds"

DESCRIPTIONS: dict[str, str] = {
    "list_monitored_services": (
        "List the Application Signals services this server can read: the services of the allowed "
        "environment(s) that reported in the last 24 hours. No arguments. Returns JSON: allowed_environments, "
        "count, services[{name, environment, reports_application_signals_metrics, key_attributes{Type, Name, "
        "Environment}}]. Copy name, environment and key_attributes from here into the other tools. Every tool "
        "of this server is bound to the allowed environment(s): services, SLOs and traces of other clusters, "
        "namespaces or accounts are never listed and a call that names one fails by design. Management "
        "(control) endpoints of the services are excluded from every tool: their requests are never listed "
        "as operations or traces."),
    "query_service_metrics": (
        "Time series of one metric of one service, counted back from now. Arguments: service_name (exact name "
        "of an allowed service), metric_name ('Latency' in ms, 'Fault' = 5xx, 'Error' = 4xx; an empty string "
        "lists the available metrics), statistic (Average, Sum, Maximum, Minimum or SampleCount; default "
        "Average), hours (1-24, default 1; a past window cannot be chosen). Returns text: a Summary block "
        "(Latest, Average, Maximum, Minimum) computed over the whole look-back, then 'Recent Values', the last "
        "10 datapoints with UTC times as MM/DD HH:MM (1-minute points up to 3 hours, 5-minute points beyond). "
        "extended_statistic is accepted but no percentile is printed; use get_endpoint_performance for a "
        "percentile. 'not found' and 'No data points' answers are normal results, not errors."),
    "get_endpoint_performance": (
        "Per-operation (endpoint) request count, faults (5xx), errors (4xx), average latency and a latency "
        "percentile of one service over the last N hours. Arguments: service_name (required, an allowed "
        "service), environment (optional; filled in from the service), hours (1-24, default 24, counted back "
        "from now), operation (optional substring filter such as 'POST /orders'), percentile (default 99), "
        "limit (default 20). Returns JSON: endpoints[{operation, service_name, total_requests, total_faults, "
        "total_errors, avg_duration_ms, p99_duration_ms}], total_endpoints, time_range_hours. The percentile "
        "is the highest datapoint of the period. When the operation filter matches exactly one operation, "
        "that single object is returned. Totals cover the whole look-back, not an incident window."),
    HELPER_TOOL: (
        "Find stored X-Ray traces of one service; returns their trace IDs for get_xray_trace. Arguments: "
        "service_name (required), environment (optional; filled in when one environment is allowed), "
        f"start_time and end_time ({_TIME}; default the last 30 minutes, at most 24 hours), has_fault (5xx), "
        "has_error (4xx), min_response_time_seconds, max_results (1-30, default 20). Returns JSON: "
        "matched_traces_scanned, matched_counts{fault, error, throttle}, response_time_s{p50, p95, max}, "
        "root_cause_summary (up to 3 groups {kind, service, path, exception, traces} over all scanned "
        "traces), then traces[] (faults first, then slowest) with trace_id, flags, http and root-cause "
        "fields. Traces are sampled: counts are not request counts."),
    "get_xray_trace": (
        "Segment tree of up to 5 X-Ray traces. Argument: trace_ids, comma-separated IDs from find_traces "
        "('1-xxxxxxxx-xxxxxxxxxxxxxxxxxxxxxxxx'; 32-hex OpenTelemetry IDs are converted). Returns JSON: "
        "traces[{trace_id, duration_s, segments[], has_errors, has_faults}], unprocessed_trace_ids (not found: "
        "not sampled, or older than 30 days). One segment per service with name, duration_ms, fault (5xx) / "
        "error (4xx) / throttle flags, http{method, url, status}, cause[{type, message}], sql{query, "
        "database_type} and nested subsegments (the calls that service made; namespace 'remote' is another "
        "service or a database, 'aws' an AWS API), 5 levels deep. A trace without a segment in an allowed "
        "environment is not returned; its ID is listed in not_in_allowed_environment. Long output is cut: "
        "ask for fewer IDs."),
    "list_change_events": (
        "Deployment and configuration change events of one service. Arguments: start_time and end_time "
        f"(required; {_TIME}), service_key_attributes (required object with Type 'Service', Name and "
        "Environment of an allowed service, as returned by list_monitored_services), comprehensive_history "
        "(default true: every event in the window; false: only the latest recorded change state), max_results "
        "(1-250, default 100). Returns JSON: change_events[{event_id, event_name, change_event_type, "
        "timestamp, seconds_since_event, account_id, region, user_name}] in time order, total_events, "
        "events_by_type. Account and user values are masked. An empty list means that no change was "
        "recorded in the window."),
    "audit_services": (
        "Application Signals audit findings for services. Arguments: service_targets (required JSON array "
        "string; each item {'Type':'service','Data':{'Service':{'Type':'Service','Name':'<service>',"
        "'Environment':'<environment>'}}}, written with double quotes; every service must be an allowed "
        f"service; wildcards are refused), start_time and end_time (both required; {_TIME}), auditors "
        "(optional comma-separated list of slo, operation_metric, trace, log, dependency_metric, "
        "top_contributor, service_quota, or 'all'; default 'slo,operation_metric'). Returns a text banner "
        "followed by JSON with AuditFindings; an empty list means the auditors found nothing in the window. "
        "Slower than the metric and trace tools; keep the window short."),
    "audit_service_operations": (
        "Audit findings for named operations (endpoints) of a service. Arguments: operation_targets "
        "(required JSON array string; each item {'Type':'service_operation','Data':{'ServiceOperation':"
        "{'Service':{'Type':'Service','Name':'<service>','Environment':'<environment>'},'Operation':"
        "'POST /orders','MetricType':'Latency'}}}, written with double quotes; MetricType is Latency, "
        "Availability, Fault or Error; operation names exactly as get_endpoint_performance prints them; an "
        f"allowed service only; wildcards are refused), start_time and end_time (both required; {_TIME}), "
        "auditors (optional; default 'operation_metric'; 'all' adds trace, log and dependency analysis). "
        "Returns a text banner followed by JSON with AuditFindings."),
    "audit_slos": (
        "Audit findings for service level objectives: whether each SLO is breached in the window and what the "
        "auditors found. Arguments: slo_targets (required JSON array string; each item {'Type':'slo','Data':"
        "{'Slo':{'SloName':'<name>'}}}, written with double quotes; SloArn may be used instead of SloName; "
        "names come from list_slos; the SLO must belong to an allowed service; wildcards are refused), "
        f"start_time and end_time (both required; {_TIME}), auditors (optional; default 'slo'; 'all' runs "
        "every auditor). Returns a text banner followed by JSON with AuditFindings."),
    "list_slos": (
        "List the service level objectives of one service. Arguments: key_attributes (required JSON object "
        "string with Type 'Service', Name and Environment of an allowed service, as returned by "
        "list_monitored_services), max_results (1-50, default 50). include_linked_accounts is always treated "
        "as false. Returns text: one block per SLO with its name, ARN (account masked), operation, creation "
        "time and service attributes, or one line saying that no SLO matches."),
    "get_slo": (
        "Configuration of one service level objective. Argument: slo_id, the name or ARN of an SLO that "
        "belongs to an allowed service (take it from list_slos). Returns text: name, evaluation type, goal "
        "(attainment goal, warning threshold, interval), the SLI definition (service key attributes, operation "
        "name, metric type LATENCY or AVAILABILITY, metric queries with their dimensions, threshold and "
        "comparison operator), dependency configuration and burn-rate windows. It does not say whether the "
        "SLO is met right now; audit_slos does."),
    "get_group_dependencies": (
        "Dependency map of the services of one environment. Arguments: group_name (required; exactly one of "
        "the allowed environment values, for example 'eks:my-cluster/my-namespace'; wildcards are refused), "
        f"start_time and end_time (optional; {_TIME}; default the last 3 hours). Returns text in three "
        "sections: intra-group dependencies (which services of the environment call each other), cross-group "
        "dependencies (calls to services outside it) and external dependencies (AWS resources), then the "
        "counts. Only calls observed in the window appear: a missing edge does not prove that no call exists."),
}


# ───────────────────────────── 호출 인자 규칙 ─────────────────────────────
# 상위 스키마에서는 선택이지만 이 배포에서는 꼭 있어야 하는 인자.
# get_endpoint_performance: service_name 이 없으면 상위 코드가 ServiceEvents 로그 경로로 가고, 로그 권한이
# 없어도 오류 대신 "엔드포인트 0개"를 돌려준다 (2026-11-17 런타임에서 확인) → 잘못된 음성 결과를 막는다.
# audit_*: 시간 범위가 없으면 상위 코드가 최근 24시간으로 조용히 바꾼다 → 조사 구간 밖의 결과를 막는다.
_WINDOW = ("start_time", "end_time")
REQUIRED_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "get_endpoint_performance": ("service_name",),
    "audit_services": _WINDOW,
    "audit_service_operations": _WINDOW,
    "audit_slos": _WINDOW,
}

# 시간 인자를 받는 상위 도구. 값이 있으면 trace_finder.parse_time 으로 해석해 'YYYY-MM-DD HH:MM:SS'(UTC)로
# 바꿔 넘긴다. 해석하지 못하면 실패다 (상위 parse_timestamp 는 예외 대신 now-24h 를 돌려준다).
# find_traces 는 trace_finder 가 같은 함수로 직접 해석한다.
TIME_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "audit_services": _WINDOW,
    "audit_service_operations": _WINDOW,
    "audit_slos": _WINDOW,
    "list_change_events": _WINDOW,
    "get_group_dependencies": _WINDOW,
}
UPSTREAM_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


# 호출 인자가 잘못됨 (상위 도구를 부르지 않는다). find_traces 와 같은 예외를 쓴다
InvalidArgument = trace_finder.InvalidArgument


class ScopeError(ValueError):
    """허용 환경 밖을 가리키는 호출. tool_message 는 모델이 읽는 설명이다."""

    def __init__(self, message: str):
        super().__init__(message)
        self.tool_message = f"Out of scope: {message}"


class ScopeConfigError(ValueError):
    """APPSIGNALS_ALLOWED_ENVIRONMENTS 가 비었거나 잘못됨. 서버를 시작하지 않는다."""


# 제어 요청 제외 규칙 (operation_filter.py). 설정이 잘못되면 서버를 시작하지 않는다
OperationExclusion = operation_filter.OperationExclusion
ExclusionConfigError = operation_filter.ExclusionConfigError
# 제어 요청을 이름으로 가리킨 호출을 거부할 때의 문구. 받은 값을 되풀이하지 않는다 (실패 문구도 모델이 읽는다)
EXCLUDED_OPERATION_TEXT = ("names an operation that this server excludes: management (control) endpoints of the "
                           "services are not available as investigation evidence")
# get_endpoint_performance: 상위 도구는 limit 개를 채우면 멈춘다. 제외할 오퍼레이션이 그 자리를 차지하지 않도록
# 이만큼 더 받아 온 뒤 요청한 수로 자른다
ENDPOINT_LIMIT_MARGIN = 10
DEFAULT_ENDPOINT_LIMIT = 20       # 상위 get_endpoints 의 limit 기본값
# get_xray_trace 결과에서 제어 요청이라 돌려주지 않은 trace id 를 적는 키
EXCLUDED_TRACES_KEY = "excluded_management_requests"


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def normalize_times(name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    """TIME_ARGUMENTS 의 인자를 해석해 상위 형식으로 바꾼 새 dict. 해석 실패·역순은 InvalidArgument."""
    labels = TIME_ARGUMENTS.get(name)
    if not labels:
        return kwargs
    out, parsed = dict(kwargs), {}
    for label in labels:
        if _blank(out.get(label)):
            continue
        parsed[label] = trace_finder.parse_time(label, out[label])
        out[label] = parsed[label].strftime(UPSTREAM_TIME_FORMAT)
    if len(parsed) == 2 and parsed["end_time"] <= parsed["start_time"]:
        raise InvalidArgument("end_time must be greater than start_time")
    return out


# ───────────────────────────── 결과 후처리 ─────────────────────────────

def to_text(result: Any) -> str:
    """도구 반환값을 텍스트 하나로 만든다. dict/list 는 공백 없는 JSON."""
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":"))


def clip(text: str, limit: int = DEFAULT_MAX_RESULT_CHARS) -> str:
    """limit 자를 넘으면 앞부분만 남기고 잘랐다는 표시를 붙인다. 반환 길이는 limit 이하."""
    if len(text) <= limit:
        return text
    marker = (f"\n\n[TRUNCATED by appsignals-mcp: result was {len(text)} characters, limit is {limit}. "
              "Only the beginning is shown. Narrow the time window, targets or auditors and call again.]")
    return text[: max(0, limit - len(marker))] + marker


# 가리는 값. 결과는 모델, Journal, 브라우저까지 간다.
ACCOUNT_MASK, PRINCIPAL_MASK, IP_MASK = "<account>", "<principal>", "<ip>"
_Q = r'\\?"'  # JSON 의 따옴표. 문자열 안에 다시 실린 JSON 에서는 \" 다
# "account_id": "…" / "AccountId": … / "AwsAccountId": … (값이 문자열이든 숫자든). 빈 문자열은 그대로 둔다
_ACCOUNT_JSON = re.compile(rf'({_Q}(?:account_id|AccountId|AwsAccountId){_Q}\s*:\s*)(?:({_Q})[^"\\]+({_Q})|\d+)')
_PRINCIPAL_KEYS = "(?:user_name|UserName)"
# 글로 출력된 키 속성 ("AwsAccountId: …")
_ACCOUNT_TEXT = re.compile(r"\b((?:account_id|AccountId|AwsAccountId)\s*[:=]\s*)\d{12}\b")
# ARN 의 계정 자리
_ARN_ACCOUNT = re.compile(r"(arn:aws[a-z-]*:[A-Za-z0-9-]*:[a-z0-9-]*:)\d{12}(?![0-9])")
# "user_name": "…" 과, 문자열 안에 다시 실린 \"user_name\": \"…\"
_PRINCIPAL_JSON = re.compile(rf'("{_PRINCIPAL_KEYS}"\s*:\s*")(?:[^"\\]|\\.)+(")')
_PRINCIPAL_NESTED = re.compile(rf'(\\"{_PRINCIPAL_KEYS}\\"\s*:\s*\\")[^"\\]+(\\")')
# RDS / ElastiCache 엔드포인트 (<이름>.<계정 고유값>.<리전>.<rds|cache>.<AWS 도메인>)
_DB_HOST = re.compile(r"(?<![A-Za-z0-9.-])((?:[A-Za-z0-9-]+\.)+)(rds|cache)" + r"\.amazonaws\.com(?:\.cn)?",
                      re.IGNORECASE)
_PRIVATE_IP = re.compile(r"(?<![0-9.])(?:10(?:\.\d{1,3}){3}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
                         r"|192\.168(?:\.\d{1,3}){2})(?![0-9])")
# EC2 내부 호스트 이름 (ip-<사설 주소를 '-' 로 이은 것>)
_PRIVATE_HOST = re.compile(r"\bip-(?:10|172-(?:1[6-9]|2\d|3[01])|192-168)(?:-\d{1,3}){2,3}(?![0-9])")


def _db_host(match: re.Match) -> str:
    labels = match.group(1).rstrip(".").lower().split(".")
    kind = match.group(2).lower()
    if kind == "rds":
        role = next((prefix.rstrip("-") for prefix in ("cluster-ro-", "cluster-custom-", "cluster-", "proxy-")
                     if len(labels) > 1 and labels[1].startswith(prefix)), "")
        return ".".join(part for part in (labels[0], role, "rds") if part)
    if labels[0] in ("master", "replica", "clustercfg") and len(labels) > 1:
        return f"{labels[0]}.{labels[1]}.cache"
    return f"{labels[0]}.cache"


def _account_json(match: re.Match) -> str:
    quote = match.group(2) or ('\\"' if match.group(1).startswith("\\") else '"')
    return f"{match.group(1)}{quote}{ACCOUNT_MASK}{quote}"


def redact(text: str, account_id: str | None = None) -> str:
    """결과·실패 문구에서 식별자를 가린다.

    - 이 계정의 ID(account_id, 기본은 환경변수 APPSIGNALS_ACCOUNT_ID) → <account>
    - JSON 키 account_id / AccountId / AwsAccountId 의 값, ARN 의 계정 자리 → <account>
    - user_name 의 값 → <principal>
    - RDS / ElastiCache 엔드포인트 → 앞 레이블 + .rds / .cache
    - 사설 IPv4 (10/8, 172.16/12, 192.168/16) → <ip>
    """
    if not text:
        return text
    # 키로 찾는 규칙을 먼저 적용한다 (따옴표 없는 숫자 값을 따옴표로 감싸야 JSON 이 깨지지 않는다)
    text = _ACCOUNT_JSON.sub(_account_json, text)
    text = _ACCOUNT_TEXT.sub(rf"\g<1>{ACCOUNT_MASK}", text)
    text = _ARN_ACCOUNT.sub(rf"\g<1>{ACCOUNT_MASK}", text)
    account = os.environ.get(ENV_ACCOUNT_ID, "") if account_id is None else account_id
    if len(account) == 12 and account.isdigit():
        text = text.replace(account, ACCOUNT_MASK)
    text = _PRINCIPAL_JSON.sub(rf"\g<1>{PRINCIPAL_MASK}\g<2>", text)
    text = _PRINCIPAL_NESTED.sub(rf"\g<1>{PRINCIPAL_MASK}\g<2>", text)
    text = _DB_HOST.sub(_db_host, text)
    text = _PRIVATE_HOST.sub(f"ip-{IP_MASK}", text)
    return _PRIVATE_IP.sub(IP_MASK, text)


# 결과에 남으면 안 되는 모양 (시험과 smoke.py 가 가린 뒤의 결과를 이 함수로 검사한다)
_IDENTIFIER_SHAPES = (
    ("12-digit account id", re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])")),
    ("private IPv4 address", _PRIVATE_IP),
    ("database endpoint host", re.compile(r"\.(?:rds|cache)" + r"\.amazonaws\.com", re.IGNORECASE)),
)


def find_identifiers(text: str) -> list[str]:
    """text 에 남아 있는 식별자 모양의 이름 목록 (없으면 빈 목록)."""
    return [label for label, pattern in _IDENTIFIER_SHAPES if pattern.search(text)]


# W9 (준비만 해 둔 전환). Harness hook 은 저장한 결과 글에 "error" 가 이스케이프되지 않은 채 있으면
# result_has_error 로 표시하고, 워크플로는 그런 호출을 근거에서 뺀다. find_traces 와 get_xray_trace 의 정상
# 결과에는 error 라는 키가 항상 있다. Gateway 의 MCP 서버 타깃 결과가 hook 에 이스케이프되지 않은 채
# 도착하는 것으로 확인되면(배포 후 점검) True 로 바꾼다. 바꾸면 결과 키 계약과 프롬프트 예시도 함께 바뀐다.
RENAME_ERROR_KEYS = False
RENAME_ERROR_KEY_TOOLS = (HELPER_TOOL, "get_xray_trace")
RENAMED_ERROR_KEY = "client_error"
_ERROR_TOKEN = re.compile(r'(?<!\\)"error"')


def rename_error_keys(text: str) -> str:
    """JSON 결과 글에서 "error" 를 "client_error" 로 바꾼다.

    유효한 JSON 에서 이스케이프되지 않은 "error" 는 키이거나 값 전체가 error 인 문자열(root_cause_summary 의
    kind)뿐이다. 문자열 값 안의 따옴표는 이스케이프되어 있어 바뀌지 않는다. 잘린 JSON 에도 쓸 수 있다.
    """
    return _ERROR_TOKEN.sub(f'"{RENAMED_ERROR_KEY}"', text)


# 상위 도구가 실패를 알리는 문자열 형태: "Error: ...", "AWS Error: ...", "Error getting SLI status: ...",
# 그리고 JSON 문자열 {"error": ...} (list_change_events — failure_reason 에서 따로 판정)
_ERROR_TEXT = re.compile(r"\s*(?:❌\s*)?(?:AWS )?Error(?: [A-Za-z ]{1,40})?:")
# audit_* : ListAuditFindings 배치가 모두 실패하면 findings 는 비고 오류 목록만 남는다
_AUDIT_ERRORS_KEY = '"ListAuditFindingsErrors"'
_AUDIT_NO_FINDINGS = re.compile(r'"AuditFindings":\s*\[\s*\]')
# 결과 dict 에 이 키 중 하나라도 내용이 있으면 "error" 키가 있어도 실패로 보지 않는다 (부분 성공)
_PAYLOAD_KEYS = ("traces", "AuditFindings", "change_events")


def _is_error_dict(result: dict) -> bool:
    return bool(result.get("error")) and not any(result.get(k) for k in _PAYLOAD_KEYS)


def failure_reason(result: Any) -> str | None:
    """상위 도구 반환값이 실패를 뜻하면 그 사유 문자열, 아니면 None.

    "찾지 못함"(No services found ..., not found ...)은 정상 응답으로 둔다 — 모델이 읽고 판단할 사실이다.
    """
    if isinstance(result, dict):
        return str(result["error"]) if _is_error_dict(result) else None
    if not isinstance(result, str):
        return None
    if _ERROR_TEXT.match(result):
        return result.strip()
    if _AUDIT_ERRORS_KEY in result and _AUDIT_NO_FINDINGS.search(result):
        return result.strip()
    # list_change_events 는 실패(인자 오류, AccessDenied, 스로틀 등)를 예외나 "Error: ..." 가 아니라
    # {"error": "...", ...} 를 직렬화한 JSON 문자열로 돌려준다 (change_tools.py). 전문을 사유로 쓴다
    # (suggestion, error_code 가 함께 들어 있다).
    stripped = result.strip()
    if stripped.startswith("{") and '"error"' in stripped:
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None
        if isinstance(parsed, dict) and _is_error_dict(parsed):
            return stripped
    return None


def failure_text(reason: str, max_chars: int = DEFAULT_MAX_RESULT_CHARS) -> str:
    """실패 사유 → 표식으로 시작하고 식별자를 가린 문구 (max_chars 이하)."""
    return FAILURE_PREFIX + clip(redact(reason), max(0, max_chars - len(FAILURE_PREFIX)))


def mark_failure(text: str) -> str:
    """이미 만들어진 실패 문구(MCP SDK 의 스키마 검증 오류, 없는 도구 등)에 표식이 없으면 붙인다."""
    text = redact(text)
    return text if MARKER in text else FAILURE_PREFIX + text


# ───────────────────────────── 환경 결속 (Scope) ─────────────────────────────
MAX_AUDIT_TARGETS = 10
MAX_TRACE_IDS = 5                 # 상위 get_xray_trace 의 상한과 같다
MAX_LOOKBACK_HOURS = 24           # ListServices 는 24시간을 넘는 구간을 받지 않는다
ENVIRONMENT_ANNOTATIONS = ("aws.local.environment", "aws_local_environment")
_XRAY_TRACE_ID = re.compile(r"1-[0-9a-fA-F]{8}-[0-9a-fA-F]{24}")
_OTEL_TRACE_ID = re.compile(r"(?:0[xX])?([0-9a-fA-F]{32})")
_SERVICE_KEYS = {"type", "name", "environment"}
_NO_GROUP_SERVICES = "No services found in group"   # 상위 group_tools._format_no_services_found 의 첫 줄
# 결과가 "배너 + {"AuditFindings": [...]}" 인 도구. finding 의 Operation 이 제어 요청이면 그 finding 을 뺀다
AUDIT_FINDING_TOOLS = ("audit_services", "audit_service_operations", "audit_slos")


def _lower_keys(value: dict) -> dict:
    return {str(key).lower(): item for key, item in value.items()}


def _short(value: Any, limit: int = 80) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _listing(names: list[str], limit: int = 20) -> str:
    """실패 문구에 넣는 이름 목록 (길어지지 않게 limit 개까지)."""
    shown = ", ".join(names[:limit])
    return shown + (f", ... ({len(names) - limit} more)" if len(names) > limit else "")


def _segment_environments(document: dict, depth: int = 0) -> set[str]:
    """X-Ray 세그먼트 문서(와 하위 세그먼트)의 aws.local.environment annotation 값."""
    found = set()
    annotations = document.get("annotations")
    if isinstance(annotations, dict):
        found |= {str(annotations[key]) for key in ENVIRONMENT_ANNOTATIONS if annotations.get(key)}
    if depth < 20:
        for sub in document.get("subsegments") or []:
            if isinstance(sub, dict):
                found |= _segment_environments(sub, depth + 1)
    return found


class Scope:
    """허용 환경(APPSIGNALS_ALLOWED_ENVIRONMENTS)에 도구 호출을 묶는다.

    - 허용 서비스 = ListServices 의 Type=Service 행 중 Environment 가 허용 목록에 있는 것 (60초 캐시)
    - 허용 SLO = 허용 서비스마다 ListServiceLevelObjectives 로 읽은 것 (60초 캐시)
    - prepare(tool, kwargs): 상위 도구를 부르기 전에 인자를 검사하고, 통과하면 정규화한 인자를 돌려준다.
      위반은 ScopeError — 상위 도구도 AWS 데이터 호출도 일어나지 않는다.
    - exclusion: 제어 요청 제외 규칙. 주지 않으면 기본값(/chaos)이다 — 규칙 없이 만들어진 Scope 도 제어 요청을
      내보내지 않는다. 제외를 끄려면 OperationExclusion(()) 을 명시한다.
    signals / xray 는 boto3 클라이언트를 돌려주는 함수다 (호출 시점에 읽는다. 시험에서는 가짜 객체).
    """

    CACHE_SECONDS = 60.0
    MAX_LIST_PAGES = 50

    def __init__(self, environments: Iterable[str], *, signals: Callable[[], Any], xray: Callable[[], Any],
                 clock: Callable[[], float] = time.monotonic, exclusion: OperationExclusion | None = None):
        self.environments = self.parse_environments(",".join(environments))
        self.exclusion = OperationExclusion() if exclusion is None else exclusion
        self._signals, self._xray, self._clock = signals, xray, clock
        self._lock = threading.Lock()
        self._services: tuple[float, list[dict], set[str]] | None = None
        self._slos: tuple[float, list[dict]] | None = None
        self._rules: dict[str, Callable[[dict, dict], dict]] = {
            "list_monitored_services": self._rule_none,
            "audit_services": self._rule_audit_services,
            "audit_service_operations": self._rule_audit_service_operations,
            "audit_slos": self._rule_audit_slos,
            "query_service_metrics": self._rule_query_service_metrics,
            "get_endpoint_performance": self._rule_get_endpoint_performance,
            "list_slos": self._rule_list_slos,
            "get_slo": self._rule_get_slo,
            "get_group_dependencies": self._rule_get_group_dependencies,
            "list_change_events": self._rule_list_change_events,
            "get_xray_trace": self._rule_get_xray_trace,
            HELPER_TOOL: self._rule_find_traces,
        }

    # ── 설정 ──
    @staticmethod
    def parse_environments(raw: str | None) -> tuple[str, ...]:
        """'eks:cluster/ns,eks:cluster/ns2' → 튜플. 비었거나 값이 잘못되면 ScopeConfigError."""
        values = []
        for item in (raw or "").split(","):
            value = item.strip()
            if not value:
                continue
            if "*" in value or not trace_finder.is_safe_value(value):
                raise ScopeConfigError(f"{ENV_ALLOWED_ENVIRONMENTS}: invalid environment value {value[:80]!r}")
            if value not in values:
                values.append(value)
        if not values:
            raise ScopeConfigError(f"{ENV_ALLOWED_ENVIRONMENTS} is not set; refusing to serve the whole account")
        return tuple(values)

    @property
    def tools(self) -> set[str]:
        """규칙이 있는 도구 이름. 노출 도구 전체와 같아야 한다 (guard 가 등록할 때 확인)."""
        return set(self._rules)

    def _allowed_text(self) -> str:
        return ", ".join(self.environments)

    def clear_cache(self) -> None:
        """허용 서비스·SLO 캐시를 비운다 (다음 호출이 다시 읽는다)."""
        with self._lock:
            self._services = self._slos = None

    # ── 허용 서비스 / SLO ──
    def _load_services(self) -> tuple[list[dict], set[str]]:
        with self._lock:
            now = self._clock()
            if self._services is not None and now - self._services[0] < self.CACHE_SECONDS:
                return self._services[1], self._services[2]
            end = datetime.now(timezone.utc)
            start = end - timedelta(hours=MAX_LOOKBACK_HOURS)
            client, rows, token, pages = self._signals(), [], None, 0
            while True:
                params: dict[str, Any] = {"StartTime": start, "EndTime": end, "MaxResults": 100}
                if token:
                    params["NextToken"] = token
                response = client.list_services(**params)
                rows.extend(response.get("ServiceSummaries") or [])
                token = response.get("NextToken")
                pages += 1
                if not token:
                    break
                if pages >= self.MAX_LIST_PAGES:  # 목록을 끝까지 읽지 못하면 범위를 판단하지 않는다
                    raise ScopeError("the service list is too long to establish the allowed scope")
            allowed, outside = [], set()
            for row in rows:
                keys = row.get("KeyAttributes") or {}
                name, environment = keys.get("Name"), keys.get("Environment")
                if keys.get("Type") == "Service" and name and environment in self.environments:
                    reports = any((ref or {}).get("Namespace") == "ApplicationSignals"
                                  for ref in row.get("MetricReferences") or [])
                    allowed.append({"Type": "Service", "Name": str(name), "Environment": str(environment),
                                    "reports": reports})
                elif name:
                    outside.add(str(name))
            allowed.sort(key=lambda item: (item["Environment"], item["Name"]))
            self._services = (now, allowed, outside)
            return allowed, outside

    def services(self) -> list[dict]:
        """허용 서비스의 KeyAttributes 목록 ({Type, Name, Environment})."""
        return [{key: item[key] for key in ("Type", "Name", "Environment")} for item in self._load_services()[0]]

    def slos(self) -> list[dict]:
        """허용 서비스에 속한 SLO ({Name, Arn})."""
        services = self.services()
        with self._lock:
            now = self._clock()
            if self._slos is not None and now - self._slos[0] < self.CACHE_SECONDS:
                return self._slos[1]
            client, found = self._signals(), []
            for keys in services:
                token, pages = None, 0
                while True:
                    params: dict[str, Any] = {"KeyAttributes": keys, "MaxResults": 50}
                    if token:
                        params["NextToken"] = token
                    response = client.list_service_level_objectives(**params)
                    for slo in response.get("SloSummaries") or []:
                        if slo.get("Name"):
                            found.append({"Name": str(slo["Name"]), "Arn": str(slo.get("Arn") or "")})
                    token = response.get("NextToken")
                    pages += 1
                    if not token:
                        break
                    if pages >= self.MAX_LIST_PAGES:
                        raise ScopeError("the SLO list is too long to establish the allowed scope")
            self._slos = (now, found)
            return found

    def describe_services(self) -> dict:
        """list_monitored_services 의 답: 허용 환경의 서비스만."""
        allowed, _ = self._load_services()
        note = ("Only services of the allowed environment(s) that reported to Application Signals in the last "
                "24 hours are listed. Every tool of this server accepts these services only.")
        if not allowed:
            note += " No service of the allowed environment(s) reported in the last 24 hours."
        return {
            "allowed_environments": list(self.environments),
            "count": len(allowed),
            "services": [{"name": item["Name"], "environment": item["Environment"],
                          "reports_application_signals_metrics": item["reports"],
                          "key_attributes": {key: item[key] for key in ("Type", "Name", "Environment")}}
                         for item in allowed],
            "note": note,
        }

    # ── 값 검사 ──
    def environment(self, value: Any, label: str = "environment", *, fill: bool = True) -> str:
        """허용 환경이면 그 값. 비어 있고 허용 환경이 하나면 그 값으로 채운다 (fill)."""
        if _blank(value):
            if fill and len(self.environments) == 1:
                return self.environments[0]
            raise ScopeError(f"{label} is required; allowed: {self._allowed_text()}")
        text = str(value).strip()
        if "*" in text:
            raise ScopeError(f"wildcards are not accepted in {label}; allowed: {self._allowed_text()}")
        if text not in self.environments:
            raise ScopeError(f"{label} {_short(text)!r} is not an allowed environment; allowed: "
                             f"{self._allowed_text()}")
        return text

    def service(self, name: Any, environment: Any = None, *, where: str = "service_name",
                unambiguous: bool = False) -> dict:
        """이름(과 환경)이 가리키는 허용 서비스의 KeyAttributes. 없으면 ScopeError.

        unambiguous: 이름만으로 서비스를 찾는 상위 도구용 (환경 인자가 없다). 같은 이름이 허용 환경 밖에도 있으면
        거부한다. 허용 환경 여러 곳에 있는 것은 받아들인다 — 상위 도구가 어느 쪽을 골라도 허용 범위 안이다.
        """
        if not isinstance(name, str) or not name.strip():
            raise ScopeError(f"{where} is required and must name a service of: {self._allowed_text()}")
        name = name.strip()
        if "*" in name:
            raise ScopeError(f"wildcards are not accepted in {where}; name one service of: {self._allowed_text()}")
        wanted = None if _blank(environment) else self.environment(environment, f"{where} environment")
        allowed, outside = self._load_services()
        matches = [item for item in allowed
                   if item["Name"] == name and (wanted is None or item["Environment"] == wanted)]
        if not matches:
            known = _listing(sorted({item["Name"] for item in allowed})) or "none reported in the last 24 hours"
            raise ScopeError(f"{where} {_short(name)!r} is not a service of the allowed environment(s) "
                             f"{self._allowed_text()}. Allowed services: {known}")
        if len(matches) > 1 and not unambiguous:
            raise ScopeError(f"{where} {_short(name)!r} exists in several allowed environments; "
                             f"pass the environment: {', '.join(item['Environment'] for item in matches)}")
        if unambiguous and name in outside:
            raise ScopeError(f"{where} {_short(name)!r} also exists outside the allowed environment(s) and this "
                             "tool finds services by name only; use get_endpoint_performance, which takes the "
                             "environment")
        return {key: matches[0][key] for key in ("Type", "Name", "Environment")}

    def _service_reference(self, raw: Any, where: str) -> dict:
        """{'Type','Name','Environment'} 또는 이름 문자열 → 허용 서비스의 KeyAttributes."""
        if isinstance(raw, str):
            return self.service(raw, where=where)
        if not isinstance(raw, dict):
            raise ScopeError(f"{where} must name a service: {{Type, Name, Environment}}")
        fields = _lower_keys(raw)
        extra = sorted(set(fields) - _SERVICE_KEYS)
        if extra:
            raise ScopeError(f"{where}: only Type, Name and Environment are accepted (got {_short(extra)})")
        if fields.get("type") not in (None, "Service"):
            raise ScopeError(f"{where}: Type must be 'Service'")
        return self.service(fields.get("name"), fields.get("environment"), where=where)

    def _slo(self, value: Any, where: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ScopeError(f"{where} is required")
        if "*" in value:
            raise ScopeError(f"wildcards are not accepted in {where}; take SLO names from list_slos")
        known = self.slos()
        if not any(value in (slo["Name"], slo["Arn"]) for slo in known):
            names = _listing(sorted(slo["Name"] for slo in known)) or "none"
            raise ScopeError(f"{where} {_short(value)!r} is not an SLO of an allowed service. Allowed SLOs: {names}")

    def _not_excluded(self, value: Any, where: str) -> None:
        """호출 인자가 제어 요청(제외 오퍼레이션)을 이름으로 가리키면 거부한다. 설정만 보고 판단한다 (AWS 호출 없음)."""
        if self.exclusion.matches(value):
            raise ScopeError(f"{where} {EXCLUDED_OPERATION_TEXT}")

    @staticmethod
    def _json_argument(value: Any, label: str, kind: type) -> Any:
        if _blank(value):
            raise ScopeError(f"{label} is required")
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            raise InvalidArgument(f"{label} must be valid JSON") from None
        if not isinstance(parsed, kind) or not parsed:
            shape = "a non-empty JSON array" if kind is list else "a non-empty JSON object"
            raise ScopeError(f"{label} is required and must be {shape}")
        return parsed

    def _targets(self, value: Any, label: str, expected: str) -> list[dict]:
        targets = self._json_argument(value, label, list)
        if len(targets) > MAX_AUDIT_TARGETS:
            raise InvalidArgument(f"{label} accepts at most {MAX_AUDIT_TARGETS} targets per call")
        out = []
        for index, target in enumerate(targets, 1):
            if not isinstance(target, dict):
                raise InvalidArgument(f"{label}[{index}] must be an object")
            fields = _lower_keys(target)
            kind = str(fields.get("type") or fields.get("target_type") or "").lower()
            if kind != expected:
                raise ScopeError(f"{label}[{index}].Type must be {expected!r}")
            out.append(fields)
        return out

    @staticmethod
    def _dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _hours(kwargs: dict) -> None:
        hours = kwargs.get("hours")
        if hours is None:
            return
        if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= MAX_LOOKBACK_HOURS:
            raise InvalidArgument(f"hours must be an integer from 1 to {MAX_LOOKBACK_HOURS}")

    # ── 도구별 규칙: (kwargs, state) → 상위 도구에 넘길 kwargs ──
    def prepare(self, tool: str, kwargs: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        rule = self._rules.get(tool)
        if rule is None:  # 규칙이 없는 도구는 부르지 않는다
            raise ScopeError(f"{tool} has no scope rule in this deployment")
        return rule(dict(kwargs), state)

    @staticmethod
    def _rule_none(kwargs: dict, state: dict) -> dict:
        return kwargs

    def _rule_find_traces(self, kwargs: dict, state: dict) -> dict:
        # 서비스 이름은 묻지 않는다. 필터식의 annotation[aws.local.environment] 가 trace 를 환경에 묶는다
        if isinstance(kwargs.get("service_name"), str) and "*" in kwargs["service_name"]:
            raise ScopeError("wildcards are not accepted in service_name")
        kwargs["environment"] = self.environment(kwargs.get("environment"))
        return kwargs

    def _rule_query_service_metrics(self, kwargs: dict, state: dict) -> dict:
        self._hours(kwargs)
        kwargs["service_name"] = self.service(kwargs.get("service_name"), unambiguous=True)["Name"]
        return kwargs

    def _rule_get_endpoint_performance(self, kwargs: dict, state: dict) -> dict:
        self._hours(kwargs)
        self._not_excluded(kwargs.get("operation"), "operation")
        keys = self.service(kwargs.get("service_name"), kwargs.get("environment"))
        kwargs["service_name"], kwargs["environment"] = keys["Name"], keys["Environment"]
        if self.exclusion:
            limit = kwargs.get("limit", DEFAULT_ENDPOINT_LIMIT)
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                state["endpoint_limit"] = limit
                kwargs["limit"] = limit + ENDPOINT_LIMIT_MARGIN
            state["endpoint_filter"] = kwargs.get("operation")
            try:  # 상위 도구가 결과에 적는 이름 (f'p{int(percentile)}')
                state["endpoint_percentile"] = f"p{int(kwargs.get('percentile', 99))}"
            except (TypeError, ValueError, OverflowError):
                pass
        return kwargs

    def _rule_list_change_events(self, kwargs: dict, state: dict) -> dict:
        attributes = kwargs.get("service_key_attributes")
        if not isinstance(attributes, dict) or not attributes:
            raise ScopeError("service_key_attributes is required: {Type, Name, Environment} of an allowed "
                             "service (see list_monitored_services)")
        kwargs["service_key_attributes"] = self._service_reference(attributes, "service_key_attributes")
        return kwargs

    def _rule_list_slos(self, kwargs: dict, state: dict) -> dict:
        attributes = self._json_argument(kwargs.get("key_attributes"), "key_attributes", dict)
        kwargs["key_attributes"] = self._dump(self._service_reference(attributes, "key_attributes"))
        kwargs["include_linked_accounts"] = False
        return kwargs

    def _rule_get_slo(self, kwargs: dict, state: dict) -> dict:
        self._slo(kwargs.get("slo_id"), "slo_id")
        return kwargs

    def _rule_get_group_dependencies(self, kwargs: dict, state: dict) -> dict:
        kwargs["group_name"] = self.environment(kwargs.get("group_name"), "group_name", fill=False)
        return kwargs

    @staticmethod
    def _no_pagination(kwargs: dict) -> None:
        if not _blank(kwargs.get("next_token")):
            raise ScopeError("next_token belongs to wildcard expansion, which is not available here")

    def _rule_audit_services(self, kwargs: dict, state: dict) -> dict:
        self._no_pagination(kwargs)
        out = []
        for index, target in enumerate(self._targets(kwargs.get("service_targets"), "service_targets", "service"), 1):
            data = target.get("data")
            fields = _lower_keys(data) if isinstance(data, dict) else {}
            reference = fields.get("service") or target.get("service") or (data if "name" in fields else None)
            keys = self._service_reference(reference, f"service_targets[{index}].Data.Service")
            out.append({"Type": "service", "Data": {"Service": keys}})
        kwargs["service_targets"] = self._dump(out)
        return kwargs

    def _rule_audit_service_operations(self, kwargs: dict, state: dict) -> dict:
        self._no_pagination(kwargs)
        label, out = "operation_targets", []
        for index, target in enumerate(self._targets(kwargs.get(label), label, "service_operation"), 1):
            where = f"{label}[{index}].Data.ServiceOperation"
            data = target.get("data")
            body = _lower_keys(data).get("serviceoperation") if isinstance(data, dict) else None
            if not isinstance(body, dict):
                raise InvalidArgument(f"{where} is required: {{Service, Operation, MetricType}}")
            fields = _lower_keys(body)
            keys = self._service_reference(fields.get("service"), f"{where}.Service")
            operation = fields.get("operation")
            if not isinstance(operation, str) or not operation.strip():
                raise InvalidArgument(f"{where}.Operation is required (exact name, see get_endpoint_performance)")
            if "*" in operation:
                raise ScopeError(f"wildcards are not accepted in {where}.Operation")
            self._not_excluded(operation, f"{where}.Operation")
            item: dict[str, Any] = {"Service": keys, "Operation": operation}
            if not _blank(fields.get("metrictype")):
                item["MetricType"] = str(fields["metrictype"])
            out.append({"Type": "service_operation", "Data": {"ServiceOperation": item}})
        kwargs[label] = self._dump(out)
        return kwargs

    def _rule_audit_slos(self, kwargs: dict, state: dict) -> dict:
        self._no_pagination(kwargs)
        out = []
        for index, target in enumerate(self._targets(kwargs.get("slo_targets"), "slo_targets", "slo"), 1):
            where = f"slo_targets[{index}].Data.Slo"
            data = target.get("data")
            body = _lower_keys(data).get("slo") if isinstance(data, dict) else None
            if not isinstance(body, dict):
                raise InvalidArgument(f"{where} is required: {{SloName}} or {{SloArn}}")
            fields = _lower_keys(body)
            key = "SloArn" if not _blank(fields.get("sloarn")) else "SloName"
            value = fields.get(key.lower())
            self._slo(value, f"{where}.{key}")
            out.append({"Type": "slo", "Data": {"Slo": {key: value}}})
        kwargs["slo_targets"] = self._dump(out)
        return kwargs

    # ── get_xray_trace ──
    @staticmethod
    def trace_ids(raw: Any) -> list[tuple[str, str]]:
        """'id1,id2' → [(받은 값, X-Ray 형식)]. 형식이 틀리거나 5개를 넘으면 InvalidArgument (AWS 호출 없음)."""
        if not isinstance(raw, str) or not raw.strip():
            raise InvalidArgument("trace_ids is required: one or more trace IDs, comma-separated")
        pairs: list[tuple[str, str]] = []
        for part in (item.strip() for item in raw.split(",")):
            if not part:
                continue
            if _XRAY_TRACE_ID.fullmatch(part):
                converted = part
            else:
                match = _OTEL_TRACE_ID.fullmatch(part)
                if not match:
                    raise InvalidArgument("trace_ids: expected '1-xxxxxxxx-xxxxxxxxxxxxxxxxxxxxxxxx' or 32 hex "
                                          f"characters, got {_short(part, 60)!r}")
                digits = match.group(1).lower()
                converted = f"1-{digits[:8]}-{digits[8:]}"
            if converted not in [xray_id for _, xray_id in pairs]:
                pairs.append((part, converted))
        if not pairs:
            raise InvalidArgument("trace_ids is required: one or more trace IDs, comma-separated")
        if len(pairs) > MAX_TRACE_IDS:
            raise InvalidArgument(f"trace_ids: at most {MAX_TRACE_IDS} trace IDs per call (got {len(pairs)})")
        return pairs

    def classify_traces(self, ids: list[str]) -> tuple[list[str], list[str], list[str], list[str]]:
        """BatchGetTraces 로 직접 읽어 (허용, 허용 환경 밖, 찾지 못함, 제어 요청) 으로 나눈다.

        허용 = 세그먼트(하위 세그먼트 포함) 중 하나라도 aws.local.environment annotation 이 허용 환경이고, 어느
        세그먼트에도 제외 경로(제어 API 의 URL, 오퍼레이션, 구간 이름)가 없는 trace. 허용 환경 밖의 trace 는 제어
        요청인지 따지지 않고 "허용 환경 밖"으로만 답한다.
        """
        client, in_scope, control, token, pages = self._xray(), {}, set(), None, 0
        allowed_environments = set(self.environments)
        while True:
            params: dict[str, Any] = {"TraceIds": ids}
            if token:
                params["NextToken"] = token
            response = client.batch_get_traces(**params)
            for trace in response.get("Traces") or []:
                trace_id = trace.get("Id")
                in_scope.setdefault(trace_id, False)
                for segment in trace.get("Segments") or []:
                    try:
                        document = json.loads(segment.get("Document") or "{}")
                    except ValueError:
                        continue
                    if not isinstance(document, dict):
                        continue
                    if not in_scope[trace_id] and _segment_environments(document) & allowed_environments:
                        in_scope[trace_id] = True
                    # 문서를 다시 직렬화해서 본다 ('/' 를 이스케이프해 적는 인코더가 있다). 모든 세그먼트를 본다
                    if trace_id not in control and self.exclusion.matches(self._dump(document)):
                        control.add(trace_id)
            token = response.get("NextToken")
            pages += 1
            if not token or pages >= 5:  # 끝까지 읽지 못한 trace 는 허용으로 보지 않는다
                break
        return ([i for i in ids if in_scope.get(i) and i not in control],
                [i for i in ids if i in in_scope and not in_scope[i]],
                [i for i in ids if i not in in_scope],
                [i for i in ids if in_scope.get(i) and i in control])

    def _rule_get_xray_trace(self, kwargs: dict, state: dict) -> dict:
        pairs = self.trace_ids(kwargs.get("trace_ids"))
        allowed, refused, missing, excluded = self.classify_traces([xray_id for _, xray_id in pairs])
        if not allowed and (refused or excluded):
            reasons = []
            if refused:
                reasons.append(f"{len(refused)} trace(s) have no segment in an allowed environment "
                               f"({self._allowed_text()})")
            if excluded:
                reasons.append(f"{len(excluded)} trace(s) are requests to a management (control) endpoint, which "
                               "this server excludes: they are not investigation evidence")
            if missing:
                reasons.append(f"{len(missing)} not found")
            raise ScopeError("; ".join(reasons))
        state.update({"refused": refused, "missing": missing, "excluded": excluded,
                      "conversions": {given: xray_id for given, xray_id in pairs if given != xray_id}})
        if not allowed:  # 찾은 trace 가 없다. 상위 도구를 부르지 않는다 (그 사이 저장된 trace 가 검사 없이 나가지 않게)
            state["skip_result"] = {"traces": [], "unprocessed_trace_ids": []}
        kwargs["trace_ids"] = ",".join(allowed)
        return kwargs

    def finish(self, tool: str, result: Any, state: dict[str, Any]) -> Any:
        """상위 도구의 정상 결과를 범위에 맞게 다듬는다.

        get_group_dependencies, get_xray_trace (환경 결속) 와 get_endpoint_performance, audit_*, get_xray_trace
        (제어 요청 제외).
        """
        if tool == "get_group_dependencies" and isinstance(result, str) and _NO_GROUP_SERVICES in result[:200]:
            # 상위 도구는 그룹에 서비스가 없으면 계정 전체의 그룹 이름(다른 클러스터의 환경 값)을 나열한다
            return ("No services found in this group for the requested window. Services appear here only "
                    f"while they report to Application Signals. Allowed environment(s): {self._allowed_text()}")
        if tool == "get_endpoint_performance":
            return self._finish_endpoints(result, state)
        if tool in AUDIT_FINDING_TOOLS:
            return self._finish_audit(result)
        if tool != "get_xray_trace" or not isinstance(result, dict):
            return result
        out = dict(result)
        excluded = list(state.get("excluded", []))
        if self.exclusion and isinstance(out.get("traces"), list):
            # 분류 뒤에 상위 도구가 읽은 내용도 한 번 더 본다 (그 사이 세그먼트가 더 저장됐을 수 있다)
            kept = []
            for trace in out["traces"]:
                if self.exclusion.matches(self._dump(trace)):
                    excluded.append(trace.get("trace_id") if isinstance(trace, dict) else None)
                else:
                    kept.append(trace)
            out["traces"] = kept
            excluded = list(dict.fromkeys(item for item in excluded if item))
        missing = list(dict.fromkeys([*state.get("missing", []), *(out.get("unprocessed_trace_ids") or [])]))
        out["unprocessed_trace_ids"] = missing
        if state.get("conversions"):
            out["trace_id_conversions"] = state["conversions"]
        out.pop("note", None)  # 상위 안내문은 이 배포에 없는 도구를 권한다
        if missing:
            out["note"] = (f"{len(missing)} trace(s) not found in X-Ray: not sampled, not stored yet, or older "
                           "than 30 days.")
        if state.get("refused"):
            out["not_in_allowed_environment"] = state["refused"]
        if excluded:
            out[EXCLUDED_TRACES_KEY] = excluded
        return out

    def _finish_endpoints(self, result: Any, state: dict[str, Any]) -> Any:
        """get_endpoint_performance: 제어 요청의 오퍼레이션 행을 빼고 건수를 다시 센다 (뺀 수는 남기지 않는다)."""
        if not self.exclusion or not isinstance(result, dict):
            return result
        if isinstance(result.get("endpoints"), list):
            rows = [row for row in result["endpoints"] if not self.exclusion.matches(self._dump(row))]
            rows = rows[:state["endpoint_limit"]] if state.get("endpoint_limit") else rows
            if state.get("endpoint_filter") and len(rows) == 1 and len(result["endpoints"]) > 1:
                # 상위 도구의 규칙 그대로: operation 필터에 하나만 맞으면 그 한 건을 돌려준다
                detail = dict(rows[0])
                for key in ("time_range_hours", "data_source"):
                    if key in result:
                        detail[key] = result[key]
                return detail
            out = dict(result)
            out["endpoints"] = rows
            for key in ("total_endpoints", "returned"):
                if key in out:
                    out[key] = len(rows)
            return out
        if "operation" in result and self.exclusion.matches(self._dump(result)):
            # operation 필터에 제어 요청 하나만 맞은 경우 (상위 도구의 단건 응답). 맞는 것이 없을 때와 같은 모양으로 답한다
            return {"total_endpoints": 0, "returned": 0, "filter_operation": state.get("endpoint_filter"),
                    "percentile": state.get("endpoint_percentile", "p99"),
                    "time_range_hours": result.get("time_range_hours"), "endpoints": [],
                    "data_source": result.get("data_source")}
        return result

    def _finish_audit(self, result: Any) -> Any:
        """audit_*: 제어 요청의 오퍼레이션에 대한 finding 을 뺀다.

        결과 글은 "배너 + JSON (+ 덧붙인 글)" 이다 (상위 audit_utils; audit_services 는 연결된 canary 상태를 뒤에
        붙인다). finding 의 Operation 이나 그 지표(MetricGraph)가 제어 요청의 것이면 그 finding 을 뺀다. JSON 을
        읽지 못하면 그대로 둔다 — 남은 언급은 guard 가 내보내기 직전에 가린다.
        """
        if not self.exclusion or not isinstance(result, str) or not self.exclusion.matches(result):
            return result
        start = result.find("{")
        if start < 0:
            return result
        try:
            body, end = json.JSONDecoder().raw_decode(result, start)
        except ValueError:
            return result
        findings = body.get("AuditFindings") if isinstance(body, dict) else None
        if not isinstance(findings, list):
            return result

        def about_control_operation(finding: Any) -> bool:
            return isinstance(finding, dict) and (
                self.exclusion.matches(str(finding.get("Operation") or ""))
                or self.exclusion.matches(json.dumps(finding.get("MetricGraph"), default=str)))

        body["AuditFindings"] = [finding for finding in findings if not about_control_operation(finding)]
        return result[:start] + json.dumps(body, indent=2, default=str) + result[end:]


# ───────────────────────────── guard ─────────────────────────────

def prepare_arguments(name: str, kwargs: dict[str, Any], *, required: tuple[str, ...] = (),
                      scope: Scope | None = None, state: dict[str, Any] | None = None) -> dict[str, Any]:
    """상위 도구를 부르기 전의 인자 처리: 필수 인자 → 시간 해석 → 환경 결속. 통과한 인자를 돌려준다.

    거부는 tool_message 가 있는 예외 (InvalidArgument, ScopeError). 앞의 두 단계는 AWS 를 부르지 않는다.
    """
    missing = [arg for arg in required if _blank(kwargs.get(arg))]
    if missing:
        raise InvalidArgument(f"{', '.join(missing)} is required for {name} in this deployment.")
    prepared = normalize_times(name, kwargs)
    if scope is not None:
        prepared = scope.prepare(name, prepared, {} if state is None else state)
    return prepared


def _run_blocking(fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    """작업 스레드에서 도구 함수를 끝까지 실행한다.

    상위 도구는 async 함수지만 안에서 boto3 를 동기로 호출한다. 서버 이벤트 루프에서 직접 await 하면
    그동안 /ping 과 다른 요청이 멈추므로 스레드의 별도 루프에서 돌린다.
    """
    if inspect.iscoroutinefunction(fn):
        return asyncio.run(fn(**kwargs))
    return fn(**kwargs)


def guard(name: str, fn: Callable[..., Any], *, error_cls: type[Exception],
          max_chars: int = DEFAULT_MAX_RESULT_CHARS,
          timeout_seconds: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
          required: tuple[str, ...] = (), scope: Scope | None = None) -> Callable[..., Any]:
    """도구 함수(fn)를 감싼 async 함수를 돌려준다. 시그니처는 fn 그대로라 입력 스키마가 바뀌지 않는다.

    - 실패(예외, 시간 초과, 실패 문자열, 인자·범위 거부)는 error_cls 예외로 바꾼다 → MCP SDK 가 isError=true
      결과로 만든다. 문구는 항상 표식(FAILURE_PREFIX)으로 시작하고 식별자를 가린다.
    - 성공 결과는 텍스트로 만들어 식별자를 가리고 max_chars 로 자른다.
    - scope 가 있으면 내보내기 직전에 결과와 실패 문구에 남은 제어 요청 경로(scope.exclusion)를 가린다. 도구별
      다듬기(scope.finish)가 놓친 것을 막는 마지막 방어선이고, 가린 수를 경고 로그에 남긴다.
    - required 에 적힌 인자가 비어 있거나, 시간 인자를 해석하지 못하거나, scope 가 거부하면 fn 을 부르지 않는다.
    fn 자체는 고치지 않는다.
    """
    if scope is not None and name not in scope.tools:
        raise ToolInventoryError(f"no scope rule for tool {name!r}; add one before exposing it")
    rename = name in RENAME_ERROR_KEY_TOOLS

    def unmention(text: str) -> str:
        if scope is None or not scope.exclusion:
            return text
        text, masked = scope.exclusion.mask(text)
        if masked:
            log.warning("tool=%s masked %d reference(s) to an excluded operation that result shaping left in",
                        name, masked)
        return text

    def failure(reason: str) -> Exception:
        return error_cls(failure_text(unmention(reason), max_chars))

    def work(kwargs: dict[str, Any]) -> Any:
        state: dict[str, Any] = {}
        prepared = prepare_arguments(name, kwargs, required=required, scope=scope, state=state)
        result = state["skip_result"] if "skip_result" in state else _run_blocking(fn, prepared)
        if scope is not None and failure_reason(result) is None:
            result = scope.finish(name, result, state)
        return result

    @functools.wraps(fn)
    async def guarded(**kwargs: Any) -> str:
        started = time.monotonic()
        outcome = "ok"
        size = 0
        try:
            try:
                result = await asyncio.wait_for(asyncio.to_thread(work, kwargs), timeout_seconds)
            except asyncio.TimeoutError:
                outcome = "timeout"
                raise failure(f"{name} did not finish within {timeout_seconds:g} seconds. "
                              "Narrow the time window or the targets and call again.") from None
            except Exception as exc:  # 인자·범위 거부, 상위 도구가 올린 예외 (boto3 오류 등)
                message = str(getattr(exc, "tool_message", ""))
                outcome = "refused" if message else "exception"
                raise failure(message or f"{type(exc).__name__}: {exc}") from exc
            reason = failure_reason(result)
            if reason is not None:
                outcome = "error_result"
                raise failure(reason)
            text = to_text(result)
            if RENAME_ERROR_KEYS and rename:
                text = rename_error_keys(text)
            text = unmention(redact(text))
            size = len(text)
            clipped = clip(text, max_chars)
            if len(clipped) != size:
                outcome = "ok_truncated"
            return clipped
        finally:
            log.info("tool=%s outcome=%s result_chars=%d seconds=%.2f", name, outcome, size,
                     time.monotonic() - started)

    return guarded
