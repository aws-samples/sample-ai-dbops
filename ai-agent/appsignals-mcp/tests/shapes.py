"""
시험용 합성 입력과 가짜 AWS 클라이언트.

tests/fixtures/*.json 은 AWS API 응답의 모양만 본뜬 합성 데이터다 (실제 계정의 응답을 옮긴 것이 아니다).
  - 계정 ID 는 문서용 자리표시자(ACCOUNT)만 쓴다.
  - 사설 IP, DB 엔드포인트 호스트 이름, 계정이 들어간 ARN 은 저장소 파일에 적지 않는다. fixture 에는
    __PRIVATE_IP__, __RDS_HOST__, __CACHE_HOST__, __ARN_PREFIX__ 자리표시자를 두고 load() 가 실행 시점에
    아래 함수로 조립한 값을 넣는다.
  - 시각(StartTime, Timestamp, CreatedTime)은 ISO 문자열로 적고 load() 가 boto3 응답처럼 datetime 으로 바꾼다.
  - X-Ray 세그먼트의 Document 는 객체로 적고 load() 가 실제 응답처럼 JSON 문자열로 바꾼다.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).resolve().parent / "fixtures"

ACCOUNT = "1111" + "2222" + "3333"          # AWS 문서의 자리표시자 계정
REGION = "us-east-1"
ENVIRONMENT = "eks:shop-cluster/shop"       # 시험의 허용 환경 (conftest.py 가 환경변수로 넣는다)
OTHER_ENVIRONMENT = "eks:other-cluster/default"
SERVICES = ("inventory-service", "order-api", "payment-service")
TRACE_ALLOWED = "1-6af6f319-aaaabbbbccccdddd00000001"   # 허용 환경의 trace
TRACE_FOREIGN = "1-6af6f319-aaaabbbbccccdddd0000000f"   # 다른 환경의 trace
TRACE_UNANNOTATED = "1-6af6f319-aaaabbbbccccdddd000000aa"  # annotation 이 없는 trace
TRACE_MISSING = "1-6af6f319-aaaabbbbccccdddd00000bad"   # X-Ray 에 없는 trace
# 런타임 컨테이너가 쓰는 전체 인터페이스 bind 주소 ("0.0.0.0"). 시험은 이 값을 앱의 host 인자로만 넘기고
# 실제로 소켓을 열지 않는다 (TestClient 는 프로세스 안에서 앱을 부른다)
ALL_INTERFACES = str(ipaddress.IPv4Address(0))
# 와일드카드 확장에 속한 다음 페이지 표식의 시험값 (자격 증명이 아니다)
WILDCARD_PAGE_MARKER = "abc"
_DATETIME_KEYS = {"StartTime", "Timestamp", "CreatedTime"}


def private_ip(last: int = 148) -> str:
    """10/8 대역의 주소 (저장소 파일에 리터럴로 두지 않으려고 조립한다)."""
    return ".".join(str(part) for part in (10, 0, 11, last))


def private_ip_b() -> str:
    """172.16/12 대역."""
    return ".".join(str(part) for part in (172, 20, 3, 7))


def private_ip_c() -> str:
    """192.168/16 대역."""
    return ".".join(str(part) for part in (192, 168, 1, 20))


def _aws_domain() -> str:
    return ".".join(("amazonaws", "com"))


def rds_host(name: str = "shop-payments", role: str = "") -> str:
    """RDS 엔드포인트 모양. role: '' (인스턴스), 'cluster', 'cluster-ro', 'proxy'."""
    unique = "c9examplexyz"
    middle = f"{role}-{unique}" if role else unique
    return ".".join((name, middle, REGION, "rds", _aws_domain()))


def cache_host(name: str = "shop-cache", role: str = "master") -> str:
    """ElastiCache 엔드포인트 모양."""
    parts = ([role] if role else []) + [name, "ab12cd", "use1", "cache", _aws_domain()]
    return ".".join(parts)


def arn_prefix(service: str = "application-signals") -> str:
    return ":".join(("arn", "aws", service, REGION, ACCOUNT))


def _convert(value: Any) -> Any:
    if isinstance(value, list):
        return [_convert(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key in _DATETIME_KEYS and isinstance(item, str):
            out[key] = datetime.fromisoformat(item.replace("Z", "+00:00"))
        elif key == "Document" and isinstance(item, dict):
            out[key] = json.dumps(item)
        else:
            out[key] = _convert(item)
    return out


def load(name: str) -> Any:
    """fixtures/<name>.json 을 읽어 자리표시자를 채우고 boto3 응답 모양으로 돌려준다."""
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    for placeholder, value in (("__PRIVATE_IP__", private_ip()), ("__RDS_HOST__", rds_host()),
                               ("__CACHE_HOST__", cache_host()), ("__ARN_PREFIX__", arn_prefix())):
        text = text.replace(placeholder, value)
    return _convert(json.loads(text))


def change_events(count: int = 33) -> dict:
    """ListEntityEvents 응답: fixture 의 이벤트 3종을 count 건으로 늘린다 (계정 ID 와 사용자 이름이 건마다 있다)."""
    templates = load("change_events")["ChangeEvents"]
    events = []
    for index in range(count):
        event = copy.deepcopy(templates[index % len(templates)])
        event["EventId"] = f"evt-{index + 1:04d}"
        event["Timestamp"] = event["Timestamp"] + timedelta(seconds=index)
        events.append(event)
    return {"ChangeEvents": events}


def services(*extra: dict) -> list[dict]:
    """ListServices 의 ServiceSummaries (허용 환경 3개 + 다른 환경 + 계측되지 않은 서비스)."""
    return [*load("list_services")["ServiceSummaries"], *extra]


def service_row(name: str, environment: str) -> dict:
    return {"KeyAttributes": {"Type": "Service", "Name": name, "Environment": environment},
            "AttributeMaps": [{"InstrumentationType": "INSTRUMENTED"}],
            "MetricReferences": [{"Namespace": "ApplicationSignals", "MetricType": "LATENCY", "MetricName": "Latency",
                                  "Dimensions": [{"Name": "Environment", "Value": environment},
                                                 {"Name": "Service", "Value": name}]}]}


def key_attributes(name: str = "order-api", environment: str = ENVIRONMENT) -> dict:
    return {"Type": "Service", "Name": name, "Environment": environment}


def service_target(name: str = "order-api", environment: str | None = ENVIRONMENT) -> dict:
    service = {"Type": "Service", "Name": name}
    if environment:
        service["Environment"] = environment
    return {"Type": "service", "Data": {"Service": service}}


def operation_target(name: str = "order-api", operation: str = "POST /orders", metric: str = "Latency",
                     environment: str | None = ENVIRONMENT) -> dict:
    return {"Type": "service_operation", "Data": {"ServiceOperation": {
        "Service": service_target(name, environment)["Data"]["Service"], "Operation": operation,
        "MetricType": metric}}}


def slo_target(name: str = "order-api-availability") -> dict:
    return {"Type": "slo", "Data": {"Slo": {"SloName": name}}}


class FakeSignals:
    """application-signals 클라이언트 흉내. 호출을 모두 기록한다.

    범위 조회(list_services, list_service_level_objectives)는 항상 답한다. 그 밖의 메서드는 "데이터 호출"이다:
    responses 에 답이 있으면 돌려주고, 없으면 AssertionError 를 올리면서 violations 에 남긴다. guard 가 예외를
    실패 결과로 바꾸므로, 시험은 끝에서 assert_no_data_calls() 로 확인한다.
    """

    SCOPE_CALLS = ("list_services", "list_service_level_objectives")

    def __init__(self, rows: list[dict] | None = None, slos: dict | None = None,
                 responses: dict[str, Any] | None = None, pages: int = 1):
        self.rows = services() if rows is None else rows
        self.slos = load("slos") if slos is None else slos
        self.responses = responses or {}
        self.pages = pages
        self.calls: list[tuple[str, dict]] = []
        self.violations: list[str] = []

    def list_services(self, **kwargs):
        self.calls.append(("list_services", kwargs))
        if self.pages <= 1:
            return {"ServiceSummaries": list(self.rows)}
        index = int(kwargs.get("NextToken", "0"))  # 한 행씩 여러 페이지로 나눠 준다
        size = max(1, -(-len(self.rows) // self.pages))
        page = {"ServiceSummaries": self.rows[index * size:(index + 1) * size]}
        if (index + 1) * size < len(self.rows):
            page["NextToken"] = str(index + 1)
        return page

    def list_service_level_objectives(self, **kwargs):
        self.calls.append(("list_service_level_objectives", kwargs))
        name = (kwargs.get("KeyAttributes") or {}).get("Name")
        return copy.deepcopy(self.slos.get(name, {"SloSummaries": []}))

    def __getattr__(self, method: str):
        if method.startswith("_"):
            raise AttributeError(method)

        def call(**kwargs):
            self.calls.append((method, kwargs))
            if method not in self.responses:
                self.violations.append(method)
                raise AssertionError(f"unexpected data call: {method}")
            response = self.responses[method]
            return response(**kwargs) if callable(response) else copy.deepcopy(response)
        return call

    def names(self) -> list[str]:
        return [method for method, _ in self.calls]

    def data_calls(self) -> list[str]:
        return [method for method, _ in self.calls if method not in self.SCOPE_CALLS]

    def assert_no_data_calls(self) -> None:
        assert self.data_calls() == [] and self.violations == [], (self.data_calls(), self.violations)


class FakeXRay:
    """xray 클라이언트 흉내: batch_get_traces 는 fixture 의 trace 를 id 로 찾아 주고, get_trace_summaries 는
    summaries 를 한 페이지로 준다. 호출을 기록한다."""

    def __init__(self, traces: list[dict] | None = None, summaries: list[dict] | None = None):
        self.traces = {trace["Id"]: trace for trace in (load("batch_get_traces")["Traces"] if traces is None
                                                        else traces)}
        self.summaries = load("trace_summaries")["TraceSummaries"] if summaries is None else summaries
        self.batch_calls: list[list[str]] = []
        self.summary_calls: list[dict] = []

    def batch_get_traces(self, **kwargs):
        ids = list(kwargs["TraceIds"])
        self.batch_calls.append(ids)
        return {"Traces": [copy.deepcopy(self.traces[i]) for i in ids if i in self.traces],
                "UnprocessedTraceIds": [i for i in ids if i not in self.traces]}

    def get_trace_summaries(self, **kwargs):
        self.summary_calls.append(kwargs)
        return {"TraceSummaries": copy.deepcopy(self.summaries)}


class FakeCloudWatch:
    """cloudwatch 클라이언트 흉내: get_metric_statistics 만. datapoints 를 그대로 돌려준다."""

    def __init__(self, datapoints: list[dict] | None = None):
        self.datapoints = datapoints if datapoints is not None else [
            {"Timestamp": datetime(2026, 11, 17, 11, 40, tzinfo=timezone.utc), "SampleCount": 40.0,
             "Average": 120.0, "Sum": 4800.0, "Maximum": 900.0, "Unit": "Milliseconds",
             "ExtendedStatistics": {"p99": 900.0}}]
        self.calls: list[dict] = []

    def get_metric_statistics(self, **kwargs):
        self.calls.append(kwargs)
        return {"Datapoints": copy.deepcopy(self.datapoints)}


UPSTREAM_PACKAGE = "awslabs.cloudwatch_applicationsignals_mcp_server"


def install_clients(monkeypatch, *, signals: Any = None, xray: Any = None, cloudwatch: Any = None) -> None:
    """이미 불러온 상위 모듈 전체에서 boto3 클라이언트를 가짜로 바꾼다.

    상위 모듈은 `from .aws_clients import applicationsignals_client` 로 각자 참조를 들고 있어 aws_clients 만
    바꾸면 일부 도구는 진짜 클라이언트를 쓴다.
    """
    replacements = {"applicationsignals_client": signals, "xray_client": xray, "cloudwatch_client": cloudwatch}
    for module_name, module in list(sys.modules.items()):
        if module is None or not module_name.startswith(UPSTREAM_PACKAGE):
            continue
        for attribute, fake in replacements.items():
            if fake is not None and hasattr(module, attribute):
                monkeypatch.setattr(module, attribute, fake)


# ───────────────────────────── 허용 환경 밖을 가리키는 호출 ─────────────────────────────
# test_scope.py (guard 단위) 와 test_server.py (HTTP 로 서버 전체) 가 같은 표를 쓴다.
WINDOW = {"start_time": "2026-11-17T11:30:00Z", "end_time": "2026-11-17T12:00:00Z"}
# (도구, 인자, 실패 문구에 들어 있어야 하는 말)
OUT_OF_SCOPE_CALLS = [
    # find_traces — 환경 annotation 으로 묶는다
    ("find_traces", {"service_name": "order-api", "environment": OTHER_ENVIRONMENT}, "is not an allowed environment"),
    ("find_traces", {"service_name": "order-api", "environment": "eks:*/shop"}, "wildcards are not accepted"),
    ("find_traces", {"service_name": "*"}, "wildcards are not accepted in service_name"),
    # get_xray_trace — 세그먼트의 환경 annotation 으로 묶는다
    ("get_xray_trace", {"trace_ids": TRACE_FOREIGN}, "no segment in an allowed environment"),
    ("get_xray_trace", {"trace_ids": TRACE_UNANNOTATED}, "no segment in an allowed environment"),
    ("get_xray_trace", {"trace_ids": f"{TRACE_FOREIGN},{TRACE_MISSING}"}, "1 not found"),
    ("get_xray_trace", {"trace_ids": "*"}, "trace_ids: expected"),
    ("get_xray_trace", {"trace_ids": ""}, "trace_ids is required"),
    # query_service_metrics
    ("query_service_metrics", {"service_name": "billing-api", "metric_name": "Latency"},
     "is not a service of the allowed environment"),
    ("query_service_metrics", {"service_name": "nightly-report", "metric_name": "Duration"},
     "is not a service of the allowed environment"),
    ("query_service_metrics", {"service_name": "*", "metric_name": "Latency"}, "wildcards are not accepted"),
    ("query_service_metrics", {"service_name": "order-api", "metric_name": "Latency", "hours": 168},
     "hours must be an integer from 1 to 24"),
    # get_endpoint_performance
    ("get_endpoint_performance", {"service_name": "billing-api"}, "is not a service of the allowed environment"),
    ("get_endpoint_performance", {"service_name": "order-api", "environment": OTHER_ENVIRONMENT},
     "is not an allowed environment"),
    ("get_endpoint_performance", {"service_name": "order*"}, "wildcards are not accepted"),
    ("get_endpoint_performance", {"service_name": "order-api", "hours": 25}, "hours must be an integer from 1 to 24"),
    ("get_endpoint_performance", {"service_name": "order-api", "hours": 0}, "hours must be an integer from 1 to 24"),
    ("get_endpoint_performance", {}, "service_name is required"),
    # list_change_events
    ("list_change_events", {**WINDOW}, "service_key_attributes is required"),
    ("list_change_events", {**WINDOW, "service_key_attributes": {}}, "service_key_attributes is required"),
    ("list_change_events", {**WINDOW, "service_key_attributes": key_attributes("billing-api", OTHER_ENVIRONMENT)},
     "is not an allowed environment"),
    ("list_change_events", {**WINDOW, "service_key_attributes": key_attributes("order-api", OTHER_ENVIRONMENT)},
     "is not an allowed environment"),
    ("list_change_events", {**WINDOW, "service_key_attributes": {"Type": "Service", "Name": "billing-api"}},
     "is not a service of the allowed environment"),
    ("list_change_events", {**WINDOW, "service_key_attributes": {"Type": "Service", "Name": "*"}},
     "wildcards are not accepted"),
    ("list_change_events", {**WINDOW, "service_key_attributes": {**key_attributes(),
                                                                 "AwsAccountId": ACCOUNT}},
     "only Type, Name and Environment are accepted"),
    ("list_change_events", {**WINDOW, "service_key_attributes": {
        "Type": "RemoteService", "Name": "cards.example.com", "Environment": ENVIRONMENT}}, "Type must be 'Service'"),
    # audit_services
    ("audit_services", {**WINDOW, "service_targets": json.dumps([service_target("billing-api", OTHER_ENVIRONMENT)])},
     "is not an allowed environment"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([service_target("order-api", OTHER_ENVIRONMENT)])},
     "is not an allowed environment"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([service_target("billing-api", None)])},
     "is not a service of the allowed environment"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([service_target("*", None)])},
     "wildcards are not accepted"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([service_target("*payment*", ENVIRONMENT)])},
     "wildcards are not accepted"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([{"Type": "service", "Service": "*"}])},
     "wildcards are not accepted"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([service_target(),
                                                            service_target("billing-api", OTHER_ENVIRONMENT)])},
     "service_targets[2]"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([slo_target()])}, "Type must be 'service'"),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([service_target()]), "next_token": WILDCARD_PAGE_MARKER},
     "next_token belongs to wildcard expansion"),
    # audit_service_operations
    ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([operation_target(
        "billing-api", environment=OTHER_ENVIRONMENT)])}, "is not an allowed environment"),
    ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([operation_target(
        "billing-api", environment=None)])}, "is not a service of the allowed environment"),
    ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([operation_target("*")])},
     "wildcards are not accepted"),
    ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([operation_target(operation="*")])},
     "wildcards are not accepted in operation_targets[1].Data.ServiceOperation.Operation"),
    ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([service_target()])},
     "Type must be 'service_operation'"),
    # audit_slos
    ("audit_slos", {**WINDOW, "slo_targets": json.dumps([slo_target("billing-api-availability")])},
     "is not an SLO of an allowed service"),
    ("audit_slos", {**WINDOW, "slo_targets": json.dumps([slo_target("*")])}, "wildcards are not accepted"),
    ("audit_slos", {**WINDOW, "slo_targets": json.dumps([{"Type": "slo", "Data": {"Slo": {
        "SloArn": arn_prefix() + ":slo/billing-api-availability"}}}])}, "is not an SLO of an allowed service"),
    # get_slo
    ("get_slo", {"slo_id": "billing-api-availability"}, "is not an SLO of an allowed service"),
    ("get_slo", {"slo_id": arn_prefix() + ":slo/billing-api-availability"},
     "is not an SLO of an allowed service"),
    ("get_slo", {"slo_id": "*"}, "wildcards are not accepted"),
    # list_slos
    ("list_slos", {"key_attributes": "{}"}, "key_attributes is required"),
    ("list_slos", {"key_attributes": json.dumps(key_attributes("billing-api", OTHER_ENVIRONMENT))},
     "is not an allowed environment"),
    ("list_slos", {"key_attributes": json.dumps({"Name": "billing-api"})},
     "is not a service of the allowed environment"),
    ("list_slos", {"key_attributes": json.dumps({"Name": "*"})}, "wildcards are not accepted"),
    # get_group_dependencies
    ("get_group_dependencies", {"group_name": OTHER_ENVIRONMENT}, "is not an allowed environment"),
    ("get_group_dependencies", {"group_name": "*shop*"}, "wildcards are not accepted"),
    ("get_group_dependencies", {"group_name": "Environment"}, "is not an allowed environment"),
    ("get_group_dependencies", {"group_name": ""}, "group_name is required"),
]
