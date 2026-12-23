"""제어 요청 제외 시험: 서비스의 제어 API(기본 /chaos — 장애 주입 스위치)로 간 요청이 어느 도구 결과에도 나오지 않는지.

  - operation_filter: 어떤 글이 제어 요청인가, 설정, 필터식 조건, 마지막 방어선(가리기)
  - trace_finder: X-Ray 로 보내는 필터식, 돌아온 요약의 재검사, 건수·root_cause_summary
  - tool_policy.Scope / guard: get_endpoint_performance 행, get_xray_trace 거부, audit_* 대상과 결과, 모든 도구의 결과
  - 서버 전체 (상위 패키지가 설치된 환경에서만, 없으면 SKIP): 상위 도구 함수를 그대로 거친 HTTP 호출

입력은 이 파일과 tests/shapes.py 가 만드는 합성 데이터다. 예제 서비스가 실제로 쓰는 이름의 모양만 본떴다:
"GET /chaos", "POST /chaos/:name"(Express), "DELETE /chaos/<name>"(Flask), 구간 이름 "request handler - /chaos/:name".
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

import operation_filter as of
import shapes
import smoke
import tool_policy as tp
import trace_finder as tf

ENV = shapes.ENVIRONMENT
WINDOW = shapes.WINDOW
NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)
DEFAULT = of.OperationExclusion()
CONTROL_OPERATIONS = ("GET /chaos", "POST /chaos", "POST /chaos/:name", "DELETE /chaos/<name>", "POST /chaos/{name}")
BUSINESS_OPERATIONS = ("POST /orders", "GET /orders/<order_id>", "GET /products/<sku>", "GET /health",
                       "InternalOperation", "Unknown")
TRACE_CONTROL = "1-6af6f319-aaaabbbbccccdddd0000c0de"    # 허용 환경의 제어 요청 trace
TRACE_CONTROL_2 = "1-6af6f319-aaaabbbbccccdddd0000c0df"


def control_url(path="/chaos/mssql-blocking?duration=600"):
    """제어 요청의 URL. 컨트롤러는 Pod 주소로 직접 부른다 (사설 주소는 저장소에 리터럴로 두지 않는다)."""
    return f"http://{shapes.private_ip(77)}:8080{path}"


def clean(text):
    """결과 글에 제어 요청이 어떤 모양으로도 없다."""
    return not DEFAULT.matches(text) and "chaos" not in text.lower()


# ───────────────────────────── operation_filter: 판정 ─────────────────────────────

@pytest.mark.parametrize("text", [
    *CONTROL_OPERATIONS, "/chaos", "/chaos/", "DELETE /chaos/mysql-lock", "request handler - /chaos/:name",
    "http://payment-service:8080/chaos", "http://payment-service/chaos/app-cpu", "payment-service:8080/chaos",
    "<ip>:8080/chaos/x", "https://shop.example.com/chaos?x=1", "GET /chaos?verbose=1", "/chaos#top", "/chaos;v=1",
    "GET /CHAOS", "GET /Chaos/Name", "GET /%63haos", "GET /chaos%2Fmysql-lock", "GET //chaos",
    '{"operation":"GET /chaos","total_requests":83}', '{\\"operation\\":\\"POST /chaos/:name\\"}',
    "the operation GET /chaos.", "(POST /chaos/:name)", "route=/chaos/<name>", "a\nGET /chaos\nb",
])
def test_control_requests_are_recognised(text):
    assert DEFAULT.matches(text)
    masked, count = DEFAULT.mask(text)
    assert count >= 1 and of.MASK in masked and clean(masked)


@pytest.mark.parametrize("text", [
    *BUSINESS_OPERATIONS, "POST /payments", "POST /reserve", "GET /stock/<sku>",
    "GET /api/chaos", "GET /orders/chaos", "GET /chaos-monkey", "GET /chaosx", "GET /chaos_engineering",
    "/chaos.json", "chaos", "the chaos scenario", "http://chaos:8080/orders", "http://chaos.example.com/orders",
    "http://shop.example.com/orders?next=/chaos", "application/chaos", "eks:shop-cluster/shop",
    "https://shop.example.com/api/chaos", "", "no slash here", "request handler - /payments",
    "inventory|shop-db.cluster.rds|5432", "payment-service:8080", "11/17 23:49: Average: 13.77 Milliseconds",
])
def test_other_paths_and_words_are_left_alone(text):
    assert not DEFAULT.matches(text)
    assert DEFAULT.mask(text) == (text, 0)


def test_values_that_are_not_text_never_match():
    for value in (None, 5, 1.5, True, ["GET /chaos"], {"operation": "GET /chaos"}, b"/chaos"):
        assert DEFAULT.matches(value) is False


def test_mask_replaces_the_path_and_everything_after_it_in_the_word():
    text = (f'{{"url":"{control_url()}","operation":"POST /chaos/:name","next":"POST /orders",'
            '"name":"request handler - /chaos/:name"}')
    masked, count = DEFAULT.mask(text)
    assert count == 3
    assert json.loads(masked) == {"url": f"http://{shapes.private_ip(77)}:8080{of.MASK}",   # 시나리오 이름·쿼리도 없다
                                  "operation": f"POST {of.MASK}", "next": "POST /orders",
                                  "name": f"request handler - {of.MASK}"}
    assert "mssql-blocking" not in masked and "duration" not in masked
    assert DEFAULT.mask(masked) == (masked, 0)   # 가린 자국은 다시 걸리지 않는다


# ───────────────────────────── operation_filter: 설정 ─────────────────────────────

def test_default_setting_is_the_sample_control_path_only():
    assert of.DEFAULT_EXCLUDED_PATHS == ("/chaos",) == DEFAULT.prefixes
    assert of.ENV_EXCLUDED_OPERATION_PATHS == "APPSIGNALS_EXCLUDED_OPERATION_PATHS" == tp.ENV_EXCLUDED_OPERATION_PATHS
    for unset in (None, "", "   "):
        assert of.OperationExclusion.from_setting(unset).prefixes == ("/chaos",)
    assert bool(DEFAULT) is True and DEFAULT.setting() == "/chaos"


def test_setting_accepts_a_list_and_can_be_switched_off():
    several = of.OperationExclusion.from_setting(" /internal/admin/ , /chaos ,/chaos, /a//b ")
    assert several.prefixes == ("/internal/admin", "/chaos", "/a/b") and several.setting() == "/internal/admin,/chaos,/a/b"
    assert several.matches("POST /internal/admin/reload") and several.matches("GET /a/b")
    assert not several.matches("GET /internal/administrator") and not several.matches("GET /internal")
    for off in ("none", "NONE", " None "):
        disabled = of.OperationExclusion.from_setting(off)
        assert not disabled and disabled.prefixes == () and disabled.setting() == "none"
        assert disabled.matches("GET /chaos") is False and disabled.mask("GET /chaos") == ("GET /chaos", 0)
        assert disabled.filter_clauses() == []


@pytest.mark.parametrize("value", ["/", "//", "chaos", "/cha os", "/*", "/chaos*", '/x" OR fault', "/x\\y", "/x\ny",
                                   "/한글", "/" + "a" * 64, ",".join(f"/p{i}" for i in range(9)), "/chaos,none"])
def test_invalid_setting_is_refused(value):
    with pytest.raises(of.ExclusionConfigError, match="APPSIGNALS_EXCLUDED_OPERATION_PATHS"):
        of.OperationExclusion.from_setting(value)


def test_filter_clauses_use_documented_operators_and_safe_literals():
    """X-Ray 필터식에는 CONTAINS / BEGINSWITH 의 부정이 문서에 없다 → 문서에 있는 annotation != 만 쓴다."""
    clauses = DEFAULT.filter_clauses()
    assert clauses == [f'annotation[aws.local.operation] != "{method} /chaos"'
                       for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")]
    for clause in of.OperationExclusion(("/chaos", "/internal/admin")).filter_clauses():
        literal = clause.split('"')[1]
        assert tf.is_safe_value(literal) and "!(" not in clause and "CONTAINS" not in clause   # 필터식에 넣어도 되는 글자
    assert len(of.OperationExclusion(("/chaos", "/internal/admin")).filter_clauses()) == 14


# ───────────────────────────── find_traces ─────────────────────────────

class PagedXRay:
    """get_trace_summaries 만 있는 가짜 클라이언트. pages 를 차례로 돌려주고 요청을 기록한다."""

    def __init__(self, pages):
        self.pages, self.requests = list(pages), []

    def get_trace_summaries(self, **kwargs):
        self.requests.append(kwargs)
        index = len(self.requests) - 1
        page = {"TraceSummaries": list(self.pages[index])}
        if index + 1 < len(self.pages):
            page["NextToken"] = f"token-{index + 1}"
        return page


def cause(service, entities, exception=None):
    path = [{"Name": entity, "Exceptions": []} for entity in entities]
    if exception:
        path[-1]["Exceptions"] = [{"Name": exception[0], "Message": exception[1]}]
    return [{"Services": [{"Name": service, "EntityPath": path}], "ClientImpacting": True}]


def summary(n, *, rt=0.1, fault=False, error=False, operation="POST /orders", url=None, **extra):
    """업무 요청의 TraceSummary (order-api 진입)."""
    base = {
        "Id": f"1-6af6f319-{n:024x}", "StartTime": NOW - timedelta(minutes=20) + timedelta(seconds=n % 600),
        "Duration": rt, "ResponseTime": rt, "HasFault": fault, "HasError": error, "HasThrottle": False,
        "IsPartial": False,
        "Http": {"HttpURL": url or "http://orders.internal:8080/orders", "HttpStatus": 500 if fault else 200,
                 "HttpMethod": operation.split(" ")[0]},
        "Annotations": {"aws.local.environment": [{"AnnotationValue": {"StringValue": ENV}}],
                        "aws.local.operation": [{"AnnotationValue": {"StringValue": operation}}],
                        "aws.local.service": [{"AnnotationValue": {"StringValue": "order-api"}}]},
        "ServiceIds": [{"Name": "order-api", "Type": "AWS::EKS::Container"}],
        "EntryPoint": {"Name": "order-api", "Type": "AWS::EKS::Container"},
        "FaultRootCauses": [], "ErrorRootCauses": [], "ResponseTimeRootCauses": [],
    }
    base.update(extra)
    return base


def control_summaries(start=900):
    """제어 요청의 TraceSummary 여러 모양. 하나하나가 건수·원인 묶음·목록에 들어가면 안 된다."""
    slow_handler = cause("order-api", ["order-api", "request handler - /chaos/:name"])
    faulted = cause("order-api", ["order-api", "DELETE /chaos/<name>"], ("RuntimeError", "scenario not running"))
    return [
        # 상태 조회: URL 과 오퍼레이션 annotation 모두 제어 경로 (필터식의 != 조건이 걸러 내는 모양)
        summary(start, rt=9.0, operation="GET /chaos", url=control_url("/chaos")),
        # 주입 시작/종료: 라우트 변수가 붙은 오퍼레이션 이름 (필터식으로는 못 거르는 모양)
        summary(start + 1, rt=8.0, operation="POST /chaos/:name", url=control_url()),
        summary(start + 2, rt=7.0, fault=True, operation="DELETE /chaos/<name>",
                url=control_url("/chaos/mysql-lock"), FaultRootCauses=faulted),
        # URL 이 없고 오퍼레이션 annotation 만 있는 경우
        summary(start + 3, rt=6.0, error=True, operation="POST /chaos/{name}", Http={}),
        # annotation 이 없고 URL 만 있는 경우 (대문자, 인코딩)
        summary(start + 4, rt=6.5, url=control_url("/CHAOS/app-cpu"), Annotations={}),
        summary(start + 5, rt=6.4, url=control_url("/%63haos"), Annotations={}),
        # 원인 경로의 구간 이름에만 제어 경로가 있는 경우
        summary(start + 6, rt=6.3, ResponseTimeRootCauses=slow_handler),
    ]


def business_summaries():
    lock = cause("order-api", ["order-api", "mysql"], ("OperationalError", "(1205) Lock wait timeout exceeded"))
    return ([summary(i, rt=5.0 + i / 100, fault=True, FaultRootCauses=lock) for i in range(4)]
            + [summary(100 + i, rt=0.05 + i / 1000) for i in range(6)])


def find(xray, exclusion=DEFAULT, **kwargs):
    kwargs.setdefault("service_name", "order-api")
    kwargs.setdefault("environment", ENV)
    return tf.find_traces(xray, now=NOW, exclusion=exclusion, **kwargs)


def test_find_traces_sends_the_exclusion_to_xray_and_reports_only_the_callers_expression():
    xray = PagedXRay([[]])
    out = json.loads(find(xray, has_fault=True))
    reported = f'service("order-api") {{ fault }} AND annotation[aws.local.environment] = "{ENV}"'
    assert xray.requests[0]["FilterExpression"] == " AND ".join([reported, *DEFAULT.filter_clauses()])
    assert xray.requests[0]["FilterExpression"].count(" != ") == 7
    # 결과의 filter_expression 은 호출 인자에서 만든 식이다. 제외 경로의 이름이 모델에게 가지 않는다
    assert out["filter_expression"] == reported and clean(json.dumps(out))
    assert tuple(out) == tuple(k for k in tf.RESULT_KEY_ORDER if k != "omitted_for_size")


def test_find_traces_without_an_exclusion_or_environment_sends_the_plain_expression():
    for exclusion in (None, of.OperationExclusion(())):
        xray = PagedXRay([[]])
        find(xray, exclusion=exclusion)
        assert xray.requests[0]["FilterExpression"] == (
            f'service("order-api") AND annotation[aws.local.environment] = "{ENV}"')
    # 환경 조건이 없으면 != 조건도 붙이지 않는다 (annotation 이 없는 trace 에 대한 동작이 문서에 없다). 결과는 여전히 거른다
    xray = PagedXRay([[*business_summaries(), *control_summaries()]])
    out = json.loads(find(xray, environment=""))
    assert xray.requests[0]["FilterExpression"] == 'service("order-api")'
    assert out["matched_traces_scanned"] == 10 and clean(json.dumps(out))


def test_control_requests_are_dropped_from_every_part_of_the_find_traces_result():
    """필터식이 놓친 제어 요청이 돌아와도 건수·응답 시간·원인 묶음·목록 어디에도 들어가지 않는다."""
    business, control = business_summaries(), control_summaries()
    mixed = [control[0], *business[:5], *control[1:4], *business[5:], *control[4:]]
    with_control = find(PagedXRay([mixed[:6], mixed[6:]]), max_results=30)
    only_business = find(PagedXRay([business[:5], business[5:]]), max_results=30)
    assert with_control == only_business            # 제외 사실 자체가 결과에 남지 않는다 (건수로도)
    out = json.loads(with_control)
    assert clean(with_control)
    assert out["matched_traces_scanned"] == 10 and out["returned"] == 10
    assert out["matched_counts"] == {"fault": 4, "error": 0, "throttle": 0}   # 제어 요청의 fault·error 는 세지 않는다
    assert out["response_time_s"]["max"] == 5.03                               # 9초짜리 제어 요청은 없다
    assert out["root_cause_summary"] == [{"kind": "fault", "service": "order-api", "path": "order-api > mysql",
                                          "exception": "OperationalError: (1205) Lock wait timeout exceeded",
                                          "traces": 4}]
    assert {t["trace_id"] for t in out["traces"]} == {s["Id"] for s in business}
    assert all(t["operations"] == ["POST /orders"] for t in out["traces"])


def test_a_window_with_only_control_requests_reads_like_an_empty_window():
    control_only = find(PagedXRay([control_summaries()]))
    empty = find(PagedXRay([[]]))
    assert control_only == empty and "No trace matched" in json.loads(empty)["note"]


def test_control_requests_do_not_use_up_the_scan_limit():
    control = [summary(10_000 + i, operation="DELETE /chaos/<name>", url=control_url("/chaos/x")) for i in range(450)]
    business = [summary(i) for i in range(200)]
    xray = PagedXRay([control, business, [summary(5000)]])
    out = json.loads(find(xray, max_results=3))
    assert len(xray.requests) == 3 and out["scan_complete"] is True     # 450 + 200 건을 받았어도 한도(500)에 닿지 않았다
    assert out["matched_traces_scanned"] == 201


def test_disabled_exclusion_keeps_control_requests():
    out = json.loads(find(PagedXRay([control_summaries()]), exclusion=of.OperationExclusion.from_setting("none")))
    assert out["matched_traces_scanned"] == 7 and "/chaos" in json.dumps(out)


# ───────────────────────────── guard 단위: 가짜 상위 함수 ─────────────────────────────

class Boom(Exception):
    """시험용 error_cls (실제 서버에서는 MCP SDK 의 ToolError)."""


def make(traces=None, responses=None, exclusion=None):
    signals, xray = shapes.FakeSignals(responses=responses), shapes.FakeXRay(traces)
    kwargs = {} if exclusion is None else {"exclusion": exclusion}
    return tp.Scope((ENV,), signals=lambda: signals, xray=lambda: xray, **kwargs), signals, xray


def call(tool, kwargs, scope, upstream):
    """guard 를 거쳐 호출한다 → (결과 글 또는 예외, 상위 함수가 받은 인자 목록)."""
    seen = []

    def fn(**received):
        seen.append(received)
        return upstream(**received) if callable(upstream) else upstream

    guarded = tp.guard(tool, fn, error_cls=Boom, required=tp.REQUIRED_ARGUMENTS.get(tool, ()), scope=scope)
    try:
        return asyncio.run(guarded(**kwargs)), seen
    except Boom as exc:
        return exc, seen


def test_a_scope_built_without_a_rule_still_excludes_the_default_paths():
    scope, _, _ = make()
    assert scope.exclusion.prefixes == ("/chaos",)
    assert not make(exclusion=of.OperationExclusion(()))[0].exclusion


def endpoint_row(operation, requests=10, service="order-api"):
    return {"operation": operation, "service_name": service, "total_requests": requests, "total_faults": 0,
            "total_errors": 0, "avg_duration_ms": 1.0, "p99_duration_ms": 2.0}


def endpoint_list(operations, **extra):
    rows = [endpoint_row(operation, 10 + index) for index, operation in enumerate(operations)]
    return {"total_endpoints": len(rows), "returned": len(rows), "filter_operation": None, "percentile": "p99",
            "time_range_hours": 1, "endpoints": rows, "data_source": "application_signals", **extra}


def test_endpoint_performance_drops_control_operations_and_recounts():
    scope, _, _ = make()
    listed = ["DELETE /chaos/<name>", "GET /chaos", "GET /health", "GET /orders/<order_id>", "InternalOperation",
              "POST /chaos", "POST /chaos/:name", "POST /orders", "Unknown"]
    outcome, seen = call("get_endpoint_performance", {"service_name": "order-api", "hours": 1}, scope,
                         endpoint_list(listed))
    out = json.loads(outcome)
    assert [row["operation"] for row in out["endpoints"]] == ["GET /health", "GET /orders/<order_id>",
                                                              "InternalOperation", "POST /orders", "Unknown"]
    assert out["total_endpoints"] == 5 == out["returned"] and clean(outcome)
    assert list(out) == ["total_endpoints", "returned", "filter_operation", "percentile", "time_range_hours",
                         "endpoints", "data_source"]     # 뺀 수를 적는 키는 없다
    # 제어 오퍼레이션이 없는 결과는 그대로다
    plain = endpoint_list(BUSINESS_OPERATIONS)
    outcome, _ = call("get_endpoint_performance", {"service_name": "order-api"}, scope, plain)
    assert json.loads(outcome) == plain


def test_endpoint_performance_limit_is_not_used_up_by_control_operations():
    """상위 도구는 limit 개에서 멈춘다. 여유분을 더해 받아 온 뒤 요청한 수로 자른다."""
    scope, _, _ = make()
    listed = ["DELETE /chaos/<name>", "GET /chaos", "GET /health", "GET /orders/<order_id>", "POST /orders"]

    def upstream(**received):
        return endpoint_list(listed[:received["limit"]])

    outcome, seen = call("get_endpoint_performance", {"service_name": "order-api", "limit": 2}, scope, upstream)
    assert seen[0]["limit"] == 2 + tp.ENDPOINT_LIMIT_MARGIN
    out = json.loads(outcome)
    assert [row["operation"] for row in out["endpoints"]] == ["GET /health", "GET /orders/<order_id>"]
    assert out["returned"] == 2 == out["total_endpoints"]
    # limit 을 주지 않으면 상위 기본값(20)에 여유분을 더한다
    _, seen = call("get_endpoint_performance", {"service_name": "order-api"}, scope, upstream)
    assert seen[0]["limit"] == tp.DEFAULT_ENDPOINT_LIMIT + tp.ENDPOINT_LIMIT_MARGIN == 30
    # 제외를 끄면 인자를 건드리지 않는다
    off, _, _ = make(exclusion=of.OperationExclusion(()))
    outcome, seen = call("get_endpoint_performance", {"service_name": "order-api", "limit": 2}, off, upstream)
    assert seen[0]["limit"] == 2 and "/chaos" in outcome


def test_endpoint_performance_operation_filter_behaves_as_if_control_operations_did_not_exist():
    scope, _, _ = make()
    # "POST" 에 업무 오퍼레이션 하나와 제어 오퍼레이션 둘이 맞는다 → 상위 도구의 단건 응답과 같은 모양으로 돌려준다
    listed = endpoint_list(["POST /chaos", "POST /chaos/:name", "POST /payments"], filter_operation="POST")
    outcome, _ = call("get_endpoint_performance", {"service_name": "payment-service", "operation": "POST"}, scope,
                      listed)
    assert json.loads(outcome) == {**endpoint_row("POST /payments", 12), "time_range_hours": 1,
                                   "data_source": "application_signals"}
    # 필터에 제어 오퍼레이션 하나만 맞아 상위 도구가 단건으로 답한 경우 → 맞는 것이 없을 때의 모양
    single = {**endpoint_row("DELETE /chaos/<name>", 4), "time_range_hours": 1, "data_source": "application_signals"}
    outcome, _ = call("get_endpoint_performance", {"service_name": "order-api", "operation": "DELETE",
                                                   "percentile": 95}, scope, single)
    assert json.loads(outcome) == {"total_endpoints": 0, "returned": 0, "filter_operation": "DELETE",
                                   "percentile": "p95", "time_range_hours": 1, "endpoints": [],
                                   "data_source": "application_signals"}
    # 필터에 제어 오퍼레이션만 여럿 맞은 경우
    outcome, _ = call("get_endpoint_performance", {"service_name": "order-api", "operation": "cha"}, scope,
                      endpoint_list(["GET /chaos", "DELETE /chaos/<name>"], filter_operation="cha"))
    out = json.loads(outcome)
    assert out["endpoints"] == [] and out["total_endpoints"] == 0 == out["returned"] and "/chaos" not in outcome


@pytest.mark.parametrize("operation", ["GET /chaos", "/chaos", "POST /chaos/:name", "DELETE /chaos/mysql-lock",
                                       "/CHAOS"])
def test_naming_a_control_operation_is_refused_before_any_aws_call(operation):
    scope, signals, xray = make()
    refusals = [
        ("get_endpoint_performance", {"service_name": "order-api", "operation": operation}),
        ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([shapes.operation_target(
            operation=operation)])}),
        ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([
            shapes.operation_target(), shapes.operation_target("payment-service", operation)])}),
    ]
    for tool, kwargs in refusals:
        outcome, seen = call(tool, kwargs, scope, "upstream-ok")
        assert isinstance(outcome, Boom) and seen == [], tool
        text = str(outcome)
        assert text.startswith(tp.FAILURE_PREFIX + "Out of scope: ") and "this server excludes" in text
        assert clean(text)                        # 받은 이름을 되풀이하지 않는다
    signals.assert_no_data_calls()
    assert xray.batch_calls == [] and xray.summary_calls == []
    # 업무 오퍼레이션은 그대로 통과한다
    outcome, seen = call("audit_service_operations", {**WINDOW, "operation_targets": json.dumps(
        [shapes.operation_target(operation="POST /orders")])}, scope, "upstream-ok")
    assert outcome == "upstream-ok" and json.loads(seen[0]["operation_targets"])[0]["Data"]["ServiceOperation"][
        "Operation"] == "POST /orders"


def audit_text(findings, banner="[MCP-OPERATION] Application Signals Operation Performance Audit\n"
                                "🎯 Scope: 2 operation target(s) | Region: us-east-1\n⏰ Time: 1–2\n\n"):
    return banner + json.dumps({"AuditFindings": findings}, indent=2, default=str)


def finding(operation, description="p99 latency above the baseline"):
    key = shapes.key_attributes("payment-service")
    return {"KeyAttributes": key, "Operation": operation, "Type": "ServiceOperation",
            "AuditorResults": [{"Auditor": "operation_metric", "Severity": "HIGH", "Description": description}],
            "MetricGraph": {"MetricDataQueries": [{"Id": "m1", "MetricStat": {"Metric": {
                "Namespace": "ApplicationSignals", "MetricName": "Latency",
                "Dimensions": [{"Name": "Operation", "Value": operation}]}}}]}}


@pytest.mark.parametrize("tool, arguments", [
    ("audit_service_operations", {**WINDOW, "operation_targets": json.dumps([shapes.operation_target()])}),
    ("audit_services", {**WINDOW, "service_targets": json.dumps([shapes.service_target()])}),
])
def test_audit_findings_about_control_operations_are_dropped(tool, arguments):
    scope, _, _ = make()
    findings = [finding("POST /payments"), finding("POST /chaos/:name"), finding("GET /chaos"),
                finding("POST /orders")]
    outcome, _ = call(tool, arguments, scope, audit_text(findings))
    assert clean(outcome) and of.MASK not in outcome            # 가린 자국 없이 finding 째로 빠졌다
    banner, _, body = outcome.partition("\n\n")
    assert banner.startswith("[MCP-OPERATION]")
    assert [f["Operation"] for f in json.loads(body)["AuditFindings"]] == ["POST /payments", "POST /orders"]
    # 제어 오퍼레이션이 없는 결과는 글자 하나 바뀌지 않는다
    plain = audit_text([finding("POST /payments"), finding("POST /orders")])
    assert call(tool, arguments, scope, plain)[0] == plain


def test_audit_text_that_only_mentions_a_control_operation_is_masked_not_dropped():
    """서비스 단위 finding 의 설명 글에 제어 오퍼레이션이 언급된 경우: finding 은 남기고 언급만 가린다."""
    scope, _, _ = make()
    mentioned = finding("POST /payments", "slower than GET /chaos and POST /chaos/:name on the same service")
    outcome, _ = call("audit_services", {**WINDOW, "service_targets": json.dumps([shapes.service_target()])}, scope,
                      audit_text([mentioned]))
    body = json.loads(outcome.partition("\n\n")[2])
    assert [f["Operation"] for f in body["AuditFindings"]] == ["POST /payments"]
    assert body["AuditFindings"][0]["AuditorResults"][0]["Description"] == (
        f"slower than GET {of.MASK} and POST {of.MASK} on the same service")
    assert clean(outcome)
    # JSON 으로 읽을 수 없는 결과도 가려서 내보낸다
    outcome, _ = call("audit_services", {**WINDOW, "service_targets": json.dumps([shapes.service_target()])}, scope,
                      "[MCP-SERVICE] Audit\n\nnot json: GET /chaos was slow")
    assert outcome == f"[MCP-SERVICE] Audit\n\nnot json: GET {of.MASK} was slow"


# ── get_xray_trace ──

def segment(service, operation, url, *, environment=ENV, subsegments=(), n=1, **extra):
    document = {"id": f"{n:016x}", "name": service, "start_time": 1794915601.0, "end_time": 1794915601.2,
                "origin": "AWS::EKS::Container",
                "annotations": {"aws.local.environment": environment, "aws.local.service": service,
                                "aws.local.operation": operation},
                "http": {"request": {"method": operation.split(" ")[0], "url": url}, "response": {"status": 200}},
                "subsegments": list(subsegments), **extra}
    return {"Id": document["id"], "Document": json.dumps(document)}


def trace(trace_id, *segments):
    return {"Id": trace_id, "Duration": 0.2, "LimitExceeded": False, "Segments": list(segments)}


def control_trace(trace_id=TRACE_CONTROL):
    """컨트롤러가 Pod 에 직접 보낸 제어 요청: 진입 구간 하나짜리 trace (Express 의 구간 이름 포함)."""
    handler = {"id": "c" * 16, "name": "request handler - /chaos/:name", "start_time": 1794915601.0,
               "end_time": 1794915601.1}
    return trace(trace_id, segment("payment-service", "POST /chaos/:name", control_url(), subsegments=[handler]))


def stored(*extra):
    return [*shapes.load("batch_get_traces")["Traces"], *extra]


def echo_traces(**received):
    return {"traces": [{"trace_id": i} for i in received["trace_ids"].split(",")], "unprocessed_trace_ids": []}


def test_a_requested_control_trace_is_refused_like_a_trace_of_another_environment():
    scope, _, xray = make(traces=stored(control_trace()))
    outcome, seen = call("get_xray_trace", {"trace_ids": TRACE_CONTROL}, scope, echo_traces)
    assert isinstance(outcome, Boom) and seen == []                    # 상위 도구를 부르지 않았다
    text = str(outcome)
    assert text.startswith(tp.FAILURE_PREFIX + "Out of scope: 1 trace(s) are requests to a management")
    assert clean(text) and xray.batch_calls == [[TRACE_CONTROL]]       # 판정용 조회 한 번뿐
    # 다른 환경의 trace, 없는 trace 와 섞여도 사유를 나눠 적는다
    ids = f"{TRACE_CONTROL},{shapes.TRACE_FOREIGN},{shapes.TRACE_MISSING}"
    outcome, seen = call("get_xray_trace", {"trace_ids": ids}, scope, echo_traces)
    assert isinstance(outcome, Boom) and seen == []
    assert ("1 trace(s) have no segment in an allowed environment" in str(outcome)
            and "1 trace(s) are requests to a management" in str(outcome) and "1 not found" in str(outcome))


def test_control_traces_are_listed_as_excluded_next_to_the_allowed_ones():
    scope, _, _ = make(traces=stored(control_trace(), control_trace(TRACE_CONTROL_2)))
    ids = f"{TRACE_CONTROL},{shapes.TRACE_ALLOWED},{shapes.TRACE_FOREIGN},{TRACE_CONTROL_2}"
    outcome, seen = call("get_xray_trace", {"trace_ids": ids}, scope, echo_traces)
    assert seen == [{"trace_ids": shapes.TRACE_ALLOWED}]               # 상위 도구에는 허용된 trace 만
    out = json.loads(outcome)
    assert list(out) == ["traces", "unprocessed_trace_ids", "not_in_allowed_environment", tp.EXCLUDED_TRACES_KEY]
    assert tp.EXCLUDED_TRACES_KEY == "excluded_management_requests"
    assert out["traces"] == [{"trace_id": shapes.TRACE_ALLOWED}]
    assert out["not_in_allowed_environment"] == [shapes.TRACE_FOREIGN]
    assert out[tp.EXCLUDED_TRACES_KEY] == [TRACE_CONTROL, TRACE_CONTROL_2]
    # 제어 요청이 없으면 그 키도 없다 (기존 모양 그대로)
    outcome, _ = call("get_xray_trace", {"trace_ids": shapes.TRACE_ALLOWED}, scope, echo_traces)
    assert json.loads(outcome) == {"traces": [{"trace_id": shapes.TRACE_ALLOWED}], "unprocessed_trace_ids": []}


def test_a_control_trace_of_another_environment_is_only_reported_as_out_of_scope():
    foreign = trace(TRACE_CONTROL, segment("billing-api", "GET /chaos", control_url("/chaos"),
                                           environment=shapes.OTHER_ENVIRONMENT))
    scope, _, _ = make(traces=[foreign])
    assert scope.classify_traces([TRACE_CONTROL]) == ([], [TRACE_CONTROL], [], [])
    outcome, _ = call("get_xray_trace", {"trace_ids": TRACE_CONTROL}, scope, echo_traces)
    assert "no segment in an allowed environment" in str(outcome) and "management" not in str(outcome)


@pytest.mark.parametrize("where", ["url", "annotation", "subsegment-name", "subsegment-url", "second-segment",
                                   "escaped-slash", "uppercase-url"])
def test_control_request_is_found_wherever_the_segment_documents_carry_it(where):
    plain = segment("order-api", "POST /orders", "http://order-api:8080/orders")
    variants = {
        "url": segment("order-api", "UnmappedOperation", control_url("/chaos")),
        "annotation": segment("order-api", "DELETE /chaos/<name>", "http://order-api:8080/"),
        "subsegment-name": segment("order-api", "InternalOperation", "http://order-api:8080/", subsegments=[
            {"id": "1" * 16, "name": "inner", "subsegments": [{"id": "2" * 16, "name": "request handler - /chaos/:name"}]}]),
        "subsegment-url": segment("order-api", "POST /orders", "http://order-api:8080/orders", subsegments=[
            {"id": "3" * 16, "name": "payment-service:8080", "namespace": "remote",
             "http": {"request": {"method": "POST", "url": "http://payment-service:8080/chaos/mssql-blocking"}}}]),
        "uppercase-url": segment("order-api", "UnmappedOperation", control_url("/Chaos/App-Cpu")),
    }
    if where == "second-segment":
        segments = [plain, segment("payment-service", "POST /chaos/:name", control_url(), n=2)]
    elif where == "escaped-slash":      # '/' 를 '\/' 로 적는 JSON 인코더가 만든 문서
        raw = segment("order-api", "GET /chaos", "http://order-api:8080/chaos")
        segments = [{"Id": raw["Id"], "Document": raw["Document"].replace("/", "\\/")}]
        assert "GET \\/chaos" in segments[0]["Document"] and "GET /chaos" not in segments[0]["Document"]
        assert json.loads(segments[0]["Document"])["annotations"]["aws.local.operation"] == "GET /chaos"
    else:
        segments = [variants[where]]
    scope, _, _ = make(traces=[trace(TRACE_CONTROL, *segments), trace(TRACE_CONTROL_2, plain)])
    assert scope.classify_traces([TRACE_CONTROL, TRACE_CONTROL_2]) == ([TRACE_CONTROL_2], [], [], [TRACE_CONTROL])


def test_upstream_trace_output_is_checked_again_before_it_leaves():
    """판정 뒤에 상위 도구가 읽은 내용에 제어 요청이 있으면 (그 사이 세그먼트가 더 저장된 경우) 그 trace 를 뺀다."""
    scope, _, _ = make()
    late = {"trace_id": shapes.TRACE_ALLOWED, "duration_s": 0.1, "segments": [
        {"name": "payment-service", "duration_ms": 3.0, "http": {"method": "POST", "url": control_url(), "status": 200},
         "subsegments": [{"name": "request handler - /chaos/:name", "duration_ms": 2.0}]}]}
    outcome, _ = call("get_xray_trace", {"trace_ids": shapes.TRACE_ALLOWED}, scope,
                      {"traces": [late], "unprocessed_trace_ids": []})
    assert json.loads(outcome) == {"traces": [], "unprocessed_trace_ids": [],
                                   tp.EXCLUDED_TRACES_KEY: [shapes.TRACE_ALLOWED]}
    assert clean(outcome)


# ── 모든 도구: 마지막 방어선 ──

LEAKS = ("GET /chaos", "POST /chaos/:name", "DELETE /chaos/<name>", "request handler - /chaos/:name",
         control_url(), "payment-service:8080/chaos/app-cpu")
VALID_CALLS = {
    "list_monitored_services": {},
    "find_traces": {"service_name": "order-api"},
    "get_xray_trace": {"trace_ids": shapes.TRACE_ALLOWED},
    "query_service_metrics": {"service_name": "order-api", "metric_name": "Latency"},
    "get_endpoint_performance": {"service_name": "order-api"},
    "list_change_events": {**WINDOW, "service_key_attributes": shapes.key_attributes()},
    "audit_services": {**WINDOW, "service_targets": json.dumps([shapes.service_target()])},
    "audit_service_operations": {**WINDOW, "operation_targets": json.dumps([shapes.operation_target()])},
    "audit_slos": {**WINDOW, "slo_targets": json.dumps([shapes.slo_target()])},
    "get_slo": {"slo_id": "order-api-availability"},
    "list_slos": {"key_attributes": json.dumps(shapes.key_attributes())},
    "get_group_dependencies": {"group_name": ENV},
}


def leaking_results():
    """도구별 다듬기가 모르는 자리에 제어 요청이 들어 있는 상위 결과들 (글, dict, 이스케이프된 JSON)."""
    text = "Dependencies:\n" + "\n".join(f"   → {leak} (calls: 3)" for leak in LEAKS)
    nested = {"unexpected": {"rows": [{"label": leak, "n": index} for index, leak in enumerate(LEAKS)]},
              "embedded": json.dumps({"operations": list(LEAKS)})}
    return {"text": text, "dict": nested, "json-text": json.dumps(nested, indent=2)}


@pytest.mark.parametrize("shape", ["text", "dict", "json-text"])
@pytest.mark.parametrize("tool", sorted(VALID_CALLS))
def test_no_tool_result_can_carry_a_control_request(tool, shape, caplog):
    assert set(VALID_CALLS) == set(tp.expected_tool_names())
    scope, _, _ = make()
    with caplog.at_level(logging.WARNING, logger="appsignals-mcp"):
        outcome, seen = call(tool, VALID_CALLS[tool], scope, leaking_results()[shape])
    assert isinstance(outcome, str) and len(seen) == 1, outcome
    assert clean(outcome), outcome
    assert of.MASK in outcome
    assert "mssql-blocking" not in outcome and "app-cpu" not in outcome and "duration" not in outcome
    if shape != "text":
        json.loads(outcome)                         # 가린 뒤에도 JSON 이다
    # 다듬기가 놓친 것을 가렸다는 사실이 런타임 로그에 남는다 (어느 도구인지와 수만)
    warnings = [r.getMessage() for r in caplog.records if "masked" in r.getMessage()]
    assert len(warnings) == 1 and f"tool={tool} masked" in warnings[0] and clean(warnings[0])


@pytest.mark.parametrize("tool", sorted(VALID_CALLS))
def test_failure_text_cannot_carry_a_control_request_either(tool):
    scope, _, _ = make()

    def raises(**received):
        raise RuntimeError(f"upstream failed while reading {LEAKS[1]} at {LEAKS[4]}")

    for upstream in (raises, f"Error: could not load {LEAKS[0]} ({LEAKS[4]})"):
        outcome, _ = call(tool, VALID_CALLS[tool], scope, upstream)
        assert isinstance(outcome, Boom) and str(outcome).startswith(tp.FAILURE_PREFIX)
        assert clean(str(outcome)) and of.MASK in str(outcome)


@pytest.mark.parametrize("tool", sorted(VALID_CALLS))
def test_results_without_control_requests_pass_through_unchanged(tool, caplog):
    """정상 동작은 그대로다: 제어 요청이 없는 결과는 한 글자도 바뀌지 않고 경고도 없다."""
    scope, _, _ = make()
    text = ("Metrics for order-api - Latency\n• 11/17 23:49: Average: 13.77 Milliseconds\n"
            "   → inventory-service:8080 (POST /reserve)\n   → shop|shop-db.cluster.rds|3306 ()\n"
            "GET /orders/<order_id> GET /api/chaos GET /chaos-monkey http://orders.internal:8080/orders?next=/chaos")
    with caplog.at_level(logging.WARNING, logger="appsignals-mcp"):
        outcome, _ = call(tool, VALID_CALLS[tool], scope, text)
    assert outcome == text and not [r for r in caplog.records if "masked" in r.getMessage()]


def test_disabled_exclusion_changes_nothing():
    scope, _, _ = make(exclusion=of.OperationExclusion.from_setting("none"))
    text = leaking_results()["text"]
    assert call("get_group_dependencies", {"group_name": ENV}, scope, text)[0] == tp.redact(text)
    outcome, seen = call("audit_service_operations", {**WINDOW, "operation_targets": json.dumps(
        [shapes.operation_target(operation="GET /chaos")])}, scope, "upstream-ok")
    assert outcome == "upstream-ok" and len(seen) == 1


# ───────────────────────────── smoke.py ─────────────────────────────

def test_smoke_fails_a_result_that_names_a_control_operation_and_warns_about_masks():
    def result(text, is_error=False):
        return {"content": [{"type": "text", "text": text}], **({"isError": True} if is_error else {})}

    leaked = json.dumps(endpoint_list(["GET /chaos", "POST /orders"]))
    row, problems = smoke.check_call({"name": "get_endpoint_performance"}, result(leaked), NOW)
    assert row["excluded_operation"] is True and problems == ["result names an excluded (management) operation"]
    row, problems = smoke.check_call({"name": "get_endpoint_performance"},
                                     result(json.dumps(endpoint_list(["POST /orders"]))), NOW)
    assert row["excluded_operation"] is False and row["masked_operations"] == 0 and problems == []
    # 실패 결과도 본다
    failure = f"{tp.FAILURE_PREFIX}upstream failed while reading DELETE /chaos/<name>"
    _, problems = smoke.check_call({"name": "list_slos", "expect_error": True}, result(failure, True), NOW)
    assert problems == ["result names an excluded (management) operation"]
    # 서버가 가린 자국은 실패가 아니라 경고다 (run_checks 가 warnings 에 남긴다)
    row, problems = smoke.check_call({"name": "get_group_dependencies"}, result(f"→ GET {of.MASK}"), NOW)
    assert row["masked_operations"] == 1 and problems == []
    # 제외를 끈 배포를 점검할 때는 보지 않는다
    row, problems = smoke.check_call({"name": "get_endpoint_performance"}, result(leaked), NOW,
                                     exclusion=of.OperationExclusion.from_setting("none"))
    assert row["excluded_operation"] is False and problems == []


def test_smoke_reads_the_same_setting_as_the_server(monkeypatch):
    monkeypatch.delenv(of.ENV_EXCLUDED_OPERATION_PATHS, raising=False)
    assert smoke.configured_exclusion().prefixes == ("/chaos",)
    monkeypatch.setenv(of.ENV_EXCLUDED_OPERATION_PATHS, "/internal/admin")
    assert smoke.configured_exclusion().prefixes == ("/internal/admin",)


class ScriptedClient:
    """smoke.run_checks 에 넘기는 가짜 클라이언트: 도구 목록과 호출 결과를 정해진 대로 답한다."""

    def __init__(self, description, text):
        self.description, self.text = description, text

    def rpc(self, label, method, params=None, *, version=None):
        if method == "initialize":
            return {"protocolVersion": params["protocolVersion"], "serverInfo": {"name": "t"}, "capabilities": {}}
        if method == "tools/list":
            return {"tools": [{"name": name, "description": self.description, "inputSchema": {"properties": {}}}
                              for name in tp.expected_tool_names()]}
        return {"content": [{"type": "text", "text": self.text}]}


def test_smoke_run_reports_masks_as_warnings_and_leaking_definitions_as_failures():
    calls = [{"name": "get_group_dependencies", "arguments": {}}]
    summary = smoke.run_checks(ScriptedClient("Lists dependencies.", f"→ GET {of.MASK} ()"), calls, clock=lambda: NOW)
    assert summary["failures"] == [] and summary["excluded_operation_paths"] == "/chaos"
    assert summary["warnings"] == ["call-get_group_dependencies-1: the server masked 1 reference(s) to an excluded "
                                   "operation that result shaping left in"]
    summary = smoke.run_checks(ScriptedClient("Never lists GET /chaos.", "ok"), calls, clock=lambda: NOW)
    assert summary["failures"] == ["tool definitions name an excluded (management) operation"]


# ───────────────────────────── 서버 전체 (상위 도구 함수를 그대로 거친다) ─────────────────────────────

HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
           "MCP-Protocol-Version": "2025-06-18"}


@pytest.fixture(scope="module")
def http(server):
    from starlette.testclient import TestClient
    app = server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, host=shapes.ALL_INTERFACES)
    with TestClient(app, base_url="http://runtime.test") as client:
        yield client


@pytest.fixture
def aws(server, monkeypatch):
    """가짜 AWS 클라이언트를 상위 모듈 전체에 끼우고, 환경 결속의 캐시를 비운다 (test_server.py 와 같은 방식)."""
    import main

    class Clients:
        def use(self, **fakes):
            for name, fake in fakes.items():
                setattr(self, name, fake)
            shapes.install_clients(monkeypatch, **fakes)
            main.SCOPE.clear_cache()

    clients = Clients()
    clients.use(signals=shapes.FakeSignals(), xray=shapes.FakeXRay(), cloudwatch=shapes.FakeCloudWatch())
    yield clients
    main.SCOPE.clear_cache()


def rpc(http, method, params=None):
    response = http.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                        "params": params or {}})
    assert response.status_code == 200, response.text
    data = next(line[5:] for line in response.text.splitlines() if line.startswith("data:")) \
        if "text/event-stream" in response.headers["content-type"] else response.text
    return json.loads(data)


def tool_call(http, name, arguments=None):
    result = rpc(http, "tools/call", {"name": name, "arguments": arguments or {}})["result"]
    return result, "".join(c["text"] for c in result["content"] if c["type"] == "text")


def operations_response(names):
    reference = {"Namespace": "ApplicationSignals", "MetricName": "Latency", "MetricType": "LATENCY"}
    return {"ServiceOperations": [{"Name": name, "MetricReferences": [
        {**reference, "Dimensions": [{"Name": "Operation", "Value": name}]}]} for name in names]}


def test_server_is_built_with_the_default_exclusion_and_never_names_it_in_the_tool_definitions(http, server):
    import main
    assert main.SCOPE.exclusion.prefixes == ("/chaos",)
    listed = rpc(http, "tools/list")["result"]
    body = json.dumps(listed, ensure_ascii=False)
    assert clean(body)                                              # 정의에는 제외 경로의 이름이 없다
    assert len(json.dumps({"tools": listed["tools"]}, ensure_ascii=False).encode()) <= tp.MAX_DEFINITIONS_BYTES
    descriptions = {tool["name"]: tool["description"] for tool in listed["tools"]}
    assert sorted(descriptions) == tp.expected_tool_names()
    assert "Management (control) endpoints of the services are excluded from every tool" in descriptions[
        "list_monitored_services"]


def test_endpoint_performance_over_http_lists_business_operations_only(http, aws):
    listed = ["DELETE /chaos/<name>", "GET /chaos", "GET /health", "GET /orders/<order_id>", "InternalOperation",
              "POST /chaos", "POST /chaos/:name", "POST /orders"]
    aws.use(signals=shapes.FakeSignals(responses={"list_service_operations": operations_response(listed)}))
    result, text = tool_call(http, "get_endpoint_performance", {"service_name": "order-api", "hours": 1})
    assert result.get("isError") in (None, False), text
    out = json.loads(text)
    assert [row["operation"] for row in out["endpoints"]] == ["GET /health", "GET /orders/<order_id>",
                                                              "InternalOperation", "POST /orders"]
    assert out["total_endpoints"] == 4 == out["returned"] and clean(text)
    assert out["endpoints"][-1]["total_requests"] == 40 and out["data_source"] == "application_signals"

    # limit: 알파벳 순 앞자리를 제어 오퍼레이션이 차지해도 요청한 수만큼 업무 오퍼레이션이 나온다
    result, text = tool_call(http, "get_endpoint_performance", {"service_name": "order-api", "hours": 1, "limit": 3})
    assert [row["operation"] for row in json.loads(text)["endpoints"]] == ["GET /health", "GET /orders/<order_id>",
                                                                          "InternalOperation"]
    # operation 필터에 업무 오퍼레이션 하나만 남으면 상위 도구의 단건 응답 모양
    result, text = tool_call(http, "get_endpoint_performance", {"service_name": "order-api", "hours": 1,
                                                                "operation": "POST"})
    assert json.loads(text)["operation"] == "POST /orders" and "endpoints" not in json.loads(text) and clean(text)
    # 제어 오퍼레이션을 이름으로 묻는 호출은 AWS 를 부르기 전에 거부된다
    aws.use(signals=shapes.FakeSignals(), cloudwatch=shapes.FakeCloudWatch())
    result, text = tool_call(http, "get_endpoint_performance", {"service_name": "order-api", "operation": "GET /chaos"})
    assert result.get("isError") is True and "this server excludes" in text and clean(text)
    assert aws.signals.calls == [] and aws.cloudwatch.calls == []


def test_find_traces_over_http_never_returns_a_control_request(http, aws):
    business, control = business_summaries(), control_summaries()
    aws.use(xray=shapes.FakeXRay(summaries=[control[0], *business, *control[1:]]))
    result, text = tool_call(http, "find_traces", {"service_name": "order-api", "max_results": 30})
    assert result.get("isError") in (None, False), text
    out = json.loads(text)
    assert clean(text) and of.MASK not in text
    assert out["matched_traces_scanned"] == 10 == out["returned"]
    assert out["matched_counts"] == {"fault": 4, "error": 0, "throttle": 0}
    assert [group["traces"] for group in out["root_cause_summary"]] == [4]
    assert {t["trace_id"] for t in out["traces"]} == {s["Id"] for s in business}
    sent = aws.xray.summary_calls[0]["FilterExpression"]
    assert sent.startswith(out["filter_expression"] + " AND ") and sent.count('!= "') == 7
    assert tuple(out) == tuple(k for k in tf.RESULT_KEY_ORDER if k != "omitted_for_size")   # 키 순서는 그대로

    # 제어 요청이 없는 구간의 결과는 제외 규칙이 없을 때와 글자까지 같다
    aws.use(xray=shapes.FakeXRay(summaries=business))
    arguments = {"service_name": "order-api", "max_results": 30, **WINDOW}
    _, with_rule = tool_call(http, "find_traces", arguments)
    without_rule = tf.find_traces(shapes.FakeXRay(summaries=business), environment=ENV, scrub=tp.redact, **arguments)
    assert with_rule == without_rule


def test_xray_trace_over_http_refuses_control_requests(http, aws):
    aws.use(xray=shapes.FakeXRay(traces=stored(control_trace())))
    result, text = tool_call(http, "get_xray_trace", {"trace_ids": TRACE_CONTROL})
    assert result.get("isError") is True and tp.MARKER in text
    assert "requests to a management (control) endpoint" in text and clean(text)
    assert aws.xray.batch_calls == [[TRACE_CONTROL]]                  # 상위 도구는 읽지 않았다

    aws.use(xray=shapes.FakeXRay(traces=stored(control_trace())))
    result, text = tool_call(http, "get_xray_trace", {"trace_ids": f"{shapes.TRACE_ALLOWED},{TRACE_CONTROL}"})
    assert result.get("isError") in (None, False), text
    out = json.loads(text)
    assert [t["trace_id"] for t in out["traces"]] == [shapes.TRACE_ALLOWED]
    assert out[tp.EXCLUDED_TRACES_KEY] == [TRACE_CONTROL] and clean(text)
    assert aws.xray.batch_calls == [[shapes.TRACE_ALLOWED, TRACE_CONTROL], [shapes.TRACE_ALLOWED]]
    assert [s["name"] for s in out["traces"][0]["segments"]] == ["order-api", "payment-service"]   # 업무 trace 는 그대로


def test_audits_over_http_refuse_control_targets_and_drop_control_findings(http, aws):
    target = shapes.operation_target("payment-service", "POST /chaos/:name")
    result, text = tool_call(http, "audit_service_operations", {**WINDOW, "operation_targets": json.dumps([target])})
    assert result.get("isError") is True and "this server excludes" in text and clean(text)
    aws.signals.assert_no_data_calls()

    findings = {"AuditFindings": [finding("POST /payments"), finding("POST /chaos/:name"), finding("GET /chaos")]}
    aws.use(signals=shapes.FakeSignals(responses={"list_audit_findings": findings,
                                                  "list_service_dependents": {"ServiceDependents": []}}))
    for tool, arguments in (
            ("audit_service_operations", {"operation_targets": json.dumps([shapes.operation_target(
                "payment-service", "POST /payments")])}),
            ("audit_services", {"service_targets": json.dumps([shapes.service_target("payment-service")])})):
        result, text = tool_call(http, tool, {**WINDOW, **arguments})
        assert result.get("isError") in (None, False), text
        body = json.loads(text[text.index("{"):])
        assert [f["Operation"] for f in body["AuditFindings"]] == ["POST /payments"], tool
        assert clean(text) and of.MASK not in text


def test_excluded_paths_setting_is_read_at_start_and_a_bad_value_stops_the_server(monkeypatch):
    main = pytest.importorskip("main", reason="requirements.txt 의 패키지가 설치된 환경에서만 실행")
    monkeypatch.delenv(tp.ENV_EXCLUDED_OPERATION_PATHS, raising=False)
    assert main.operation_exclusion().prefixes == ("/chaos",)
    assert main.configure_environment()["excluded_operation_paths"] == "/chaos"
    monkeypatch.setenv(tp.ENV_EXCLUDED_OPERATION_PATHS, "/chaos,/internal/admin")
    assert main.configure_environment()["excluded_operation_paths"] == "/chaos,/internal/admin"
    monkeypatch.setenv(tp.ENV_EXCLUDED_OPERATION_PATHS, "none")
    assert not main.operation_exclusion() and main.configure_environment()["excluded_operation_paths"] == "none"
    for bad in ("chaos", "/", "/*"):
        monkeypatch.setenv(tp.ENV_EXCLUDED_OPERATION_PATHS, bad)
        with pytest.raises(SystemExit, match="APPSIGNALS_EXCLUDED_OPERATION_PATHS"):
            main.configure_environment()
        with pytest.raises(SystemExit, match="APPSIGNALS_EXCLUDED_OPERATION_PATHS"):
            main.build_server()      # 허용 환경 다음에 이 값을 본다. 잘못되면 상위 패키지를 건드리기 전에 멈춘다
