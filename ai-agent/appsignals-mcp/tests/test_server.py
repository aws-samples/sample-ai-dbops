"""
main.build_server() 가 상위 서버 객체에 정책을 실제로 적용하는지 시험 (AWS·네트워크 없음).

상위 패키지(requirements.txt)가 설치된 환경에서만 돈다. HTTP 는 Starlette TestClient 로 프로세스 안에서 호출한다.
AWS 클라이언트는 가짜 객체(tests/shapes.py)로 바꾼다. 상위 도구 함수는 그대로 실행된다.
"""

import asyncio
import json
import re
import time
from datetime import datetime, timezone

import pytest

pytest.importorskip("awslabs.cloudwatch_applicationsignals_mcp_server",
                    reason="requirements.txt 의 패키지가 설치된 환경에서만 실행")
pytest.importorskip("starlette.testclient")

from botocore.exceptions import ClientError  # noqa: E402

import main  # noqa: E402
import shapes  # noqa: E402
import tool_policy  # noqa: E402
import trace_finder  # noqa: E402

ENV = shapes.ENVIRONMENT
WINDOW = shapes.WINDOW
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
           "MCP-Protocol-Version": "2025-06-18"}
DENIED = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized to perform x"}}, "Op")


@pytest.fixture(scope="module")
def upstream_tools(upstream_snapshot):
    """정책 적용 전 상위 서버의 도구 (이름 → 정의). 서버는 conftest.py 의 server fixture 가 한 번만 만든다."""
    return upstream_snapshot["tools"]


@pytest.fixture(scope="module")
def upstream_functions(upstream_snapshot):
    """정책 적용 전 상위 서버가 각 도구에 등록해 둔 함수."""
    return upstream_snapshot["functions"]


@pytest.fixture(scope="module")
def tools(server):
    return {t.name: t.model_dump(by_alias=True, exclude_none=True) for t in asyncio.run(server.list_tools())}


@pytest.fixture(scope="module")
def http(server):
    from starlette.testclient import TestClient
    app = server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, host=shapes.ALL_INTERFACES)
    with TestClient(app, base_url="http://runtime.test") as client:
        yield client


@pytest.fixture
def aws(server, monkeypatch):
    """가짜 AWS 클라이언트 세 개를 상위 모듈 전체에 끼우고, 환경 결속의 캐시를 비운다."""
    class Clients:
        signals, xray, cloudwatch = shapes.FakeSignals(), shapes.FakeXRay(), shapes.FakeCloudWatch()

        def use(self, **fakes):
            for name, fake in fakes.items():
                setattr(self, name, fake)
            shapes.install_clients(monkeypatch, **fakes)
            main.SCOPE.clear_cache()

    clients = Clients()
    clients.use(signals=shapes.FakeSignals(), xray=shapes.FakeXRay(), cloudwatch=shapes.FakeCloudWatch())
    yield clients
    main.SCOPE.clear_cache()


def rpc(http, method, params=None, headers=HEADERS):
    response = http.post("/mcp", headers=headers,
                         json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert response.status_code == 200, response.text
    data = next(line[5:] for line in response.text.splitlines() if line.startswith("data:")) \
        if "text/event-stream" in response.headers["content-type"] else response.text
    return json.loads(data)


def call(http, name, arguments=None):
    result = rpc(http, "tools/call", {"name": name, "arguments": arguments or {}})["result"]
    text = "".join(c["text"] for c in result["content"] if c["type"] == "text")
    return result, text


def failed(result, text):
    """실패 결과의 공통 모양: isError, 고정 표식, 텍스트 블록 하나."""
    return (result.get("isError") is True and tool_policy.MARKER in text and len(result["content"]) == 1
            and "structuredContent" not in result)


# ───────────────────────────── 도구 목록 ─────────────────────────────

def test_pinned_upstream_version_and_inventory(upstream_tools):
    from importlib import metadata
    assert metadata.version(tool_policy.UPSTREAM_DISTRIBUTION) == tool_policy.UPSTREAM_VERSION
    assert sorted(upstream_tools) == sorted([*tool_policy.EXPOSED_UPSTREAM_TOOLS,
                                             *tool_policy.REMOVED_UPSTREAM_TOOLS])
    assert len(upstream_tools) == 38


def test_every_upstream_tool_marked_not_read_only_is_removed(upstream_tools):
    writers = sorted(n for n, t in upstream_tools.items() if (t.get("annotations") or {}).get("readOnlyHint") is False)
    assert writers == ["batch_delete_instrumentations_by_arns", "batch_delete_instrumentations_by_scope",
                       "create_instrumentation", "delete_instrumentation"]
    assert all(n in tool_policy.REMOVED_UPSTREAM_TOOLS for n in writers)


def test_server_exposes_exactly_the_curated_tools(tools):
    assert sorted(tools) == [
        "audit_service_operations", "audit_services", "audit_slos", "find_traces", "get_endpoint_performance",
        "get_group_dependencies", "get_slo", "get_xray_trace", "list_change_events", "list_monitored_services",
        "list_slos", "query_service_metrics"]


def test_no_write_or_unavailable_tool_is_exposed(tools):
    for name in ("create_instrumentation", "delete_instrumentation", "batch_delete_instrumentations_by_scope",
                 "batch_delete_instrumentations_by_arns", "search_transaction_spans", "query_rum_events"):
        assert name not in tools
    assert not [n for n in tools if re.match(r"(create|delete|batch_delete|update|put)_", n)]
    assert all(t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False
               for t in tools.values())


def test_wrapped_functions_are_the_ones_upstream_registered(upstream_functions):
    for name, fn in upstream_functions.items():
        if name not in tool_policy.WRAPPER_SERVED_TOOLS:
            assert main.upstream_function(name) is fn, name


def test_upstream_schemas_are_unchanged_and_descriptions_are_our_own(tools, upstream_tools):
    for name in tool_policy.EXPOSED_UPSTREAM_TOOLS:  # 래퍼가 답하는 list_monitored_services 도 스키마는 같다
        assert tools[name]["inputSchema"] == upstream_tools[name]["inputSchema"], name
        assert tools[name]["description"] == tool_policy.DESCRIPTIONS[name] != upstream_tools[name]["description"]
        assert "outputSchema" not in tools[name]  # 텍스트만 돌려준다
    assert tools["find_traces"]["description"] == tool_policy.DESCRIPTIONS["find_traces"]
    for name, tool in tools.items():
        assert len(tool["description"]) <= 800, name
        for removed in tool_policy.REMOVED_UPSTREAM_TOOLS:
            assert not re.search(rf"\b{removed}\b", tool["description"]), (name, removed)


def test_tool_definitions_stay_within_24000_bytes(http, tools):
    """상위 설명을 쓰던 때는 59,006바이트였다. 정의 전체가 매 요청의 모델 입력에 실린다."""
    definitions = len(json.dumps({"tools": list(tools.values())}, ensure_ascii=False).encode())
    response = http.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    body = len(response.content)
    assert definitions <= tool_policy.MAX_DEFINITIONS_BYTES == 24000, definitions
    assert body <= 24000, body
    assert max(len(json.dumps(t, ensure_ascii=False).encode()) for t in tools.values()) <= 3000


def test_helper_tool_schema_is_plain(tools):
    schema = tools["find_traces"]["inputSchema"]
    assert schema["required"] == ["service_name"]
    assert {k: v["type"] for k, v in schema["properties"].items()} == {
        "service_name": "string", "environment": "string", "start_time": "string", "end_time": "string",
        "has_fault": "boolean", "has_error": "boolean", "min_response_time_seconds": "number",
        "max_results": "integer"}
    text = json.dumps(schema)
    assert "anyOf" not in text and "$ref" not in text and "null" not in text
    assert "get_xray_trace" in tools["find_traces"]["description"]
    assert "allowed environment" in schema["properties"]["environment"]["description"]


def test_building_twice_fails_closed(server):
    with pytest.raises(tool_policy.ToolInventoryError):
        main.build_server()


# ───────────────────────────── HTTP (stateless streamable HTTP) ─────────────────────────────

def test_ping(http):
    response = http.get("/ping")
    assert response.status_code == 200 and response.json() == {"status": "Healthy"}


@pytest.mark.parametrize("version", ["2025-03-26", "2025-06-18"])
def test_initialize(http, version):
    result = rpc(http, "initialize", {"protocolVersion": version, "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "1"}})["result"]
    assert result["protocolVersion"] == version
    assert result["serverInfo"]["name"] == "cloudwatch-applicationsignals"
    assert "tools" in result["capabilities"]


def test_tools_list_over_http_without_a_session(http, tools):
    listed = rpc(http, "tools/list")["result"]["tools"]
    assert [t["name"] for t in listed] == list(tools)
    assert "nextCursor" not in rpc(http, "tools/list")["result"]


def test_failures_made_by_the_sdk_carry_the_marker_too(http, aws):
    """없는 도구, 스키마에 맞지 않는 인자는 guard 에 닿기 전에 MCP SDK 가 실패로 만든다 → 미들웨어가 표식을 붙인다."""
    result, text = call(http, "create_instrumentation", {})
    assert failed(result, text) and "Unknown tool" in text
    assert text.startswith("APPSIGNALS_TOOL_ERROR: ")

    result, text = call(http, "find_traces", {})  # 필수 인자 누락 (스키마 검증)
    assert failed(result, text) and "service_name" in text and text.startswith("APPSIGNALS_TOOL_ERROR: ")

    result, text = call(http, "find_traces", {"service_name": "order-api", "has_fault": "sometimes"})
    assert failed(result, text) and "has_fault" in text
    assert aws.xray.summary_calls == []
    # guard 가 만든 실패는 SDK 가 앞에 도구 이름을 붙인다. 표식은 한 번만 있다
    result, text = call(http, "find_traces", {"service_name": 'x" OR fault'})
    assert failed(result, text) and text.count(tool_policy.MARKER) == 1
    assert text.startswith("Error executing tool find_traces: APPSIGNALS_TOOL_ERROR: Invalid argument: service_name")
    # 성공 결과와 tools/list 는 건드리지 않는다
    result, text = call(http, "list_monitored_services")
    assert result.get("isError") in (None, False) and tool_policy.MARKER not in text


# ───────────────────────────── find_traces ─────────────────────────────

def test_find_traces_over_http_is_bound_to_the_allowed_environment(http, aws):
    result, text = call(http, "find_traces", {"service_name": "order-api", "has_fault": True})
    assert result.get("isError") in (None, False) and "structuredContent" not in result
    out = json.loads(text)
    assert tuple(out) == tuple(k for k in trace_finder.RESULT_KEY_ORDER if k != "omitted_for_size")
    assert out["environment"] == ENV  # 인자를 주지 않아도 허용 환경으로 채워진다
    reported = f'service("order-api") {{ fault }} AND annotation[aws.local.environment] = "{ENV}"'
    # X-Ray 로 보내는 식에는 제어 요청 제외 조건이 덧붙고, 결과에는 호출 인자에서 만든 식만 적는다
    # (test_operation_exclusion.py 가 덧붙는 조건과 결과를 본다)
    assert aws.xray.summary_calls[0]["FilterExpression"] == " AND ".join(
        [reported, *tool_policy.OperationExclusion().filter_clauses()])
    assert out["filter_expression"] == reported
    assert out["traces"][0]["trace_id"] == shapes.TRACE_ALLOWED
    assert out["matched_counts"] == {"fault": 2, "error": 1, "throttle": 0}
    assert out["root_cause_summary"][0] == {
        "kind": "fault", "service": "payment-service", "path": "order-api > payment-service > shop-payments.rds",
        "exception": "OperationalError: (20003) Adaptive Server connection timed out (shop-payments...",
        "traces": 2}
    assert tool_policy.find_identifiers(text) == []
    assert trace_finder.summary_end_in_preview(text) <= 1100

    aws.use(xray=shapes.FakeXRay())
    result, text = call(http, "find_traces", {"service_name": "order-api", "environment": shapes.OTHER_ENVIRONMENT})
    assert failed(result, text) and "is not an allowed environment" in text
    result, text = call(http, "find_traces", {"service_name": 'x" OR fault'})
    assert failed(result, text) and "Invalid argument: service_name" in text
    assert aws.xray.summary_calls == []  # 거부와 검증 실패는 AWS 를 부르지 않는다


def test_find_traces_function_refuses_an_environment_the_guard_did_not_check(server, aws):
    """등록된 함수 자체도 허용 환경만 받는다 (guard 의 범위 규칙을 거치지 않고 불려도 X-Ray 를 조회하지 않는다)."""
    inner = server._tool_manager.get_tool("find_traces").fn.__wrapped__
    arguments = {"service_name": "order-api", "start_time": "", "end_time": "", "has_fault": False,
                 "has_error": False, "min_response_time_seconds": 0, "max_results": 5}
    for environment in ("", shapes.OTHER_ENVIRONMENT):
        with pytest.raises(tool_policy.ScopeError):
            inner(environment=environment, **arguments)
    assert aws.xray.summary_calls == []
    assert json.loads(inner(environment=ENV, **arguments))["environment"] == ENV
    assert len(aws.xray.summary_calls) == 1


def test_error_key_rename_is_prepared_but_switched_off(http, aws, monkeypatch):
    assert tool_policy.RENAME_ERROR_KEYS is False
    _, text = call(http, "find_traces", {"service_name": "order-api"})
    assert '"error":' in text and "client_error" not in text
    _, text = call(http, "get_xray_trace", {"trace_ids": shapes.TRACE_ALLOWED})
    assert "client_error" not in text

    monkeypatch.setattr(tool_policy, "RENAME_ERROR_KEYS", True)
    for tool, arguments in (("find_traces", {"service_name": "order-api"}),
                            ("find_traces", {"service_name": "order-api", "has_error": True}),
                            ("get_xray_trace", {"trace_ids": shapes.TRACE_ALLOWED})):
        result, text = call(http, tool, arguments)
        assert result.get("isError") in (None, False)
        assert '"error"' not in text, tool  # hook 의 result_has_error 판정에 걸리는 글이 없다
        json.loads(text)
    out = json.loads(call(http, "find_traces", {"service_name": "order-api"})[1])
    assert list(out["matched_counts"]) == ["fault", "client_error", "throttle"]
    assert out["traces"][2]["client_error"] is True and "error_root_cause" in out["traces"][2]
    assert [g["kind"] for g in out["root_cause_summary"]] == ["fault", "client_error", "slow"]
    # 다른 도구의 결과는 바뀌지 않는다
    aws.use(signals=shapes.FakeSignals(responses={"list_entity_events": {"ChangeEvents": []}}))
    _, text = call(http, "list_change_events", {**WINDOW, "service_key_attributes": shapes.key_attributes()})
    assert json.loads(text)["total_events"] == 0


# ───────────────────────────── 환경 결속: 서버 전체 ─────────────────────────────

@pytest.mark.parametrize("tool, arguments, fragment", shapes.OUT_OF_SCOPE_CALLS,
                         ids=[f"{tool}-{index}" for index, (tool, _, _) in enumerate(shapes.OUT_OF_SCOPE_CALLS)])
def test_every_registered_tool_refuses_out_of_scope_calls(http, aws, tool, arguments, fragment):
    result, text = call(http, tool, arguments)
    assert failed(result, text) and fragment in text, text
    aws.signals.assert_no_data_calls()
    assert aws.xray.summary_calls == [] and aws.cloudwatch.calls == []
    assert len(aws.xray.batch_calls) <= (1 if tool == "get_xray_trace" else 0)


def test_list_monitored_services_is_served_by_the_wrapper(http, aws):
    result, text = call(http, "list_monitored_services")
    assert result.get("isError") in (None, False)
    assert len(result["content"]) == 1 and "structuredContent" not in result
    out = json.loads(text)
    assert out["allowed_environments"] == [ENV] and out["count"] == 3
    assert [s["name"] for s in out["services"]] == list(shapes.SERVICES)
    assert "billing-api" not in text and "nightly-report" not in text and shapes.OTHER_ENVIRONMENT not in text
    assert aws.signals.names() == ["list_services"]  # 상위 함수는 불리지 않았다 (그 출력은 글이다)

    aws.use(signals=shapes.FakeSignals(rows=[shapes.service_row(f"service-{i:04d}", ENV) for i in range(400)]))
    result, text = call(http, "list_monitored_services")
    assert result.get("isError") in (None, False)
    assert len(text) == 12000 and "[TRUNCATED by appsignals-mcp: result was" in text
    assert text.startswith('{"allowed_environments":["eks:shop-cluster/shop"],"count":400,')


def test_scope_lookup_failure_is_an_mcp_error(http, aws):
    class Denied:
        def list_services(self, **kwargs):
            raise DENIED

        def batch_get_traces(self, **kwargs):
            raise DENIED

    aws.use(signals=Denied(), xray=Denied())
    for tool, arguments in (("list_monitored_services", {}),
                            ("query_service_metrics", {"service_name": "order-api", "metric_name": "Latency"}),
                            ("get_xray_trace", {"trace_ids": shapes.TRACE_ALLOWED})):
        result, text = call(http, tool, arguments)
        assert failed(result, text) and "AccessDeniedException" in text, tool


# ───────────────────────────── 상위 도구를 거치는 호출 ─────────────────────────────

def test_upstream_failures_become_mcp_errors(http, aws):
    aws.use(signals=shapes.FakeSignals(responses={"get_service": lambda **kwargs: (_ for _ in ()).throw(DENIED)}))
    result, text = call(http, "query_service_metrics", {"service_name": "order-api", "metric_name": "Latency"})
    assert failed(result, text) and "AWS Error: not authorized to perform x" in text  # 상위의 "AWS Error: ..." 문자열

    result, text = call(http, "audit_services", {**WINDOW, "service_targets": "not json"})
    assert failed(result, text) and "service_targets must be valid JSON" in text

    def deny(**kwargs):
        raise DENIED

    aws.use(signals=shapes.FakeSignals(responses={"list_audit_findings": deny,
                                                  "list_service_dependents": {"ServiceDependents": []}}))
    result, text = call(http, "audit_services", {**WINDOW, "service_targets": json.dumps([shapes.service_target()])})
    assert failed(result, text) and "ListAuditFindingsErrors" in text and "AccessDeniedException" in text


def test_query_service_metrics_prints_utc_times(http, aws):
    """상위 도구는 데이터포인트 시각을 프로세스의 지역 시간대로 찍는다. 서버는 시간대를 UTC 로 고정한다."""
    from dateutil.tz import tzlocal
    assert time.tzname[0] == "UTC" and time.timezone == 0
    moment = datetime(2026, 11, 17, 11, 40, tzinfo=timezone.utc).timestamp()
    points = [{"Timestamp": datetime.fromtimestamp(moment + 60 * i, tzlocal()), "Average": 100.0 + i,
               "Unit": "Milliseconds"} for i in range(3)]  # botocore 가 돌려주는 모양 (지역 시간대)
    reference = {"MetricName": "Latency", "Namespace": "ApplicationSignals", "MetricType": "LATENCY",
                 "Dimensions": [{"Name": "Environment", "Value": ENV}, {"Name": "Service", "Value": "order-api"}]}
    aws.use(signals=shapes.FakeSignals(responses={"get_service": {"Service": {"MetricReferences": [reference]}}}),
            cloudwatch=shapes.FakeCloudWatch(points))
    result, text = call(http, "query_service_metrics", {"service_name": "order-api", "metric_name": "Latency"})
    assert result.get("isError") in (None, False), text
    assert "Recent Values:\n• 11/17 11:40: Average: 100.00 Milliseconds\n• 11/17 11:41: Average: 101.00" in text
    assert aws.signals.data_calls() == ["get_service"]
    assert aws.signals.calls[-1][1]["KeyAttributes"] == shapes.key_attributes("order-api")
    assert aws.cloudwatch.calls[0]["Dimensions"] == reference["Dimensions"]


def test_endpoint_performance_uses_application_signals_metrics(http, aws):
    key = shapes.key_attributes("order-api")
    ref = {"Namespace": "ApplicationSignals", "MetricName": "Latency", "MetricType": "LATENCY",
           "Dimensions": [{"Name": "Operation", "Value": "POST /orders"}]}
    aws.use(signals=shapes.FakeSignals(responses={"list_service_operations": {
        "ServiceOperations": [{"Name": "POST /orders", "MetricReferences": [ref]}]}}))
    result, text = call(http, "get_endpoint_performance", {"service_name": "order-api", "hours": 1})
    assert result.get("isError") in (None, False), text
    out = json.loads(text)
    assert out["data_source"] == "application_signals"
    assert out["endpoints"][0]["operation"] == "POST /orders" and out["endpoints"][0]["total_requests"] == 40
    assert out["endpoints"][0]["p99_duration_ms"] == 900.0
    assert aws.signals.data_calls() == ["list_service_operations"]
    assert aws.signals.calls[-1][1]["KeyAttributes"] == key  # 허용 환경의 서비스로 정해졌다
    assert len(aws.cloudwatch.calls) == 1

    # service_name 없이 부르면 상위 코드는 로그 경로에서 "0개"를 돌려준다 → 여기서 막는다
    aws.use(signals=shapes.FakeSignals(), cloudwatch=shapes.FakeCloudWatch())
    result, text = call(http, "get_endpoint_performance", {"hours": 1})
    assert failed(result, text) and "service_name is required" in text
    assert aws.signals.calls == [] and aws.cloudwatch.calls == []


def test_change_events_are_masked_and_failures_become_mcp_errors(http, aws):
    """list_change_events 는 실패를 {"error": ...} JSON 문자열로 돌려준다 → isError 로 바꾼다."""
    attributes = shapes.key_attributes("order-api")
    result, text = call(http, "list_change_events", {"start_time": "2026-11-17T10:00:00Z",
                                                     "end_time": "2026-11-17T09:00:00Z",
                                                     "service_key_attributes": attributes})  # AWS 호출 전 검증
    assert failed(result, text) and "end_time must be greater than start_time" in text
    result, text = call(http, "list_change_events", {"start_time": "an hour ago", "end_time": "now",
                                                     "service_key_attributes": attributes})
    assert failed(result, text) and "start_time must be ISO-8601" in text
    result, text = call(http, "list_change_events", dict(WINDOW))
    assert failed(result, text) and "service_key_attributes is required" in text
    assert aws.signals.calls == []

    def deny(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized to perform x"}},
                          "ListEntityEvents")

    aws.use(signals=shapes.FakeSignals(responses={"list_entity_events": deny}))
    result, text = call(http, "list_change_events", {**WINDOW, "service_key_attributes": attributes})
    assert failed(result, text) and "AccessDeniedException" in text and "not authorized to perform x" in text

    # 정상: 33건마다 계정 ID 와 사용자 이름이 있다 → 모두 가린다
    aws.use(signals=shapes.FakeSignals(responses={"list_entity_events": shapes.change_events(33)}))
    result, text = call(http, "list_change_events", {**WINDOW, "service_key_attributes": {"Name": "order-api"}})
    assert result.get("isError") in (None, False), text
    out = json.loads(text)
    assert out["total_events"] == 33 and out["events_by_type"] == {"DEPLOYMENT": 22, "CONFIGURATION": 11}
    assert {e["account_id"] for e in out["change_events"]} == {"<account>"}
    assert {e["user_name"] for e in out["change_events"]} == {"<principal>", ""}  # 빈 값은 그대로
    assert tool_policy.find_identifiers(text) == []
    for leaked in (shapes.ACCOUNT, "deployer@example.com", "ExampleOperator", "alex"):
        assert leaked not in text
    sent = aws.signals.calls[-1][1]
    assert sent["Entity"] == attributes  # 허용 서비스의 속성으로 정규화되어 넘어갔다
    assert datetime.fromtimestamp(sent["StartTime"], timezone.utc) == datetime(2026, 11, 17, 11, 30,
                                                                               tzinfo=timezone.utc)

    # comprehensive_history=false (ListServiceStates) 도 같은 서비스로 걸러진다
    states = {"ServiceStates": [
        {"Service": attributes, "LatestChangeEvents": shapes.change_events(2)["ChangeEvents"]},
        {"Service": shapes.key_attributes("billing-api", shapes.OTHER_ENVIRONMENT),
         "LatestChangeEvents": shapes.change_events(5)["ChangeEvents"]}]}
    aws.use(signals=shapes.FakeSignals(responses={"list_service_states": states}))
    result, text = call(http, "list_change_events", {**WINDOW, "service_key_attributes": attributes,
                                                     "comprehensive_history": False})
    assert result.get("isError") in (None, False) and json.loads(text)["total_events"] == 2


def test_xray_trace_through_the_upstream_tool_is_filtered_and_masked(http, aws):
    ids = f"{shapes.TRACE_ALLOWED},{shapes.TRACE_FOREIGN},{shapes.TRACE_MISSING}"
    result, text = call(http, "get_xray_trace", {"trace_ids": ids})
    assert result.get("isError") in (None, False), text
    out = json.loads(text)
    assert list(out) == ["traces", "unprocessed_trace_ids", "note", "not_in_allowed_environment"]
    assert [t["trace_id"] for t in out["traces"]] == [shapes.TRACE_ALLOWED]
    assert out["unprocessed_trace_ids"] == [shapes.TRACE_MISSING]
    assert out["not_in_allowed_environment"] == [shapes.TRACE_FOREIGN]
    assert "billing-api" not in text
    # 범위 판정용 조회 한 번 + 상위 도구의 조회 한 번 (허용된 trace 만)
    assert aws.xray.batch_calls == [[shapes.TRACE_ALLOWED, shapes.TRACE_FOREIGN, shapes.TRACE_MISSING],
                                    [shapes.TRACE_ALLOWED]]
    trace = out["traces"][0]
    assert trace["has_faults"] is True and [s["name"] for s in trace["segments"]] == ["order-api", "payment-service"]
    order, payment = trace["segments"]
    assert order["http"] == {"method": "POST", "url": "http://<ip>:8080/orders", "status": 502}
    assert [s["name"] for s in order["subsegments"]] == ["payment-service", "mysql"]
    assert order["subsegments"][1]["sql"] == {"query": "INSERT INTO orders (sku, qty) VALUES (?, ?)",
                                              "database_type": "MySQL"}
    assert payment["cause"] == [{"type": "OperationalError", "message":
                                 "(20003) Adaptive Server connection timed out (shop-payments.rds:1433) from <ip>"}]
    assert tool_policy.find_identifiers(text) == []
    assert "search_transaction_spans" not in text  # 상위 안내문은 이 배포에 없는 도구를 권한다

    aws.use(xray=shapes.FakeXRay())
    result, text = call(http, "get_xray_trace", {"trace_ids": shapes.TRACE_FOREIGN})
    assert failed(result, text) and "no segment in an allowed environment" in text
    assert aws.xray.batch_calls == [[shapes.TRACE_FOREIGN]]  # 상위 도구는 불리지 않았다
    result, text = call(http, "get_xray_trace", {"trace_ids": "not-a-trace-id"})
    assert failed(result, text) and "trace_ids: expected" in text and len(aws.xray.batch_calls) == 1


def test_audit_services_sends_the_requested_window_and_canonical_targets(http, aws):
    finding = {"AuditFindings": [{"KeyAttributes": shapes.key_attributes("payment-service"),
                                  "Operation": "POST /payments", "Type": "operation_metric",
                                  "AuditorResults": [{"Auditor": "operation_metric", "Severity": "CRITICAL",
                                                      "Description": "Fault rate 62% (threshold 5%)"}]}]}
    aws.use(signals=shapes.FakeSignals(responses={"list_audit_findings": finding,
                                                  "list_service_dependents": {"ServiceDependents": []}}))
    targets = json.dumps([{"Type": "service", "Service": "payment-service"}])
    result, text = call(http, "audit_services", {"service_targets": targets, "start_time": "2026-11-17 11:30:00",
                                                 "end_time": "2026-11-17T21:00:00+09:00", "auditors": "all"})
    assert result.get("isError") in (None, False), text
    assert "Fault rate 62%" in text and "[MCP-SERVICE]" in text
    name, sent = next(c for c in aws.signals.calls if c[0] == "list_audit_findings")
    assert sent["AuditTargets"] == [shapes.service_target("payment-service")]
    assert sent["StartTime"] == datetime(2026, 11, 17, 11, 30, tzinfo=timezone.utc)  # 최근 24시간으로 바뀌지 않았다
    assert sent["EndTime"] == datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
    assert aws.signals.data_calls() == ["list_audit_findings", "list_service_dependents"]

    aws.use(signals=shapes.FakeSignals())
    for arguments, fragment in (({"service_targets": targets}, "start_time, end_time is required"),
                                ({"service_targets": targets, "start_time": "yesterday", "end_time": "now"},
                                 "start_time must be ISO-8601")):
        result, text = call(http, "audit_services", arguments)
        assert failed(result, text) and fragment in text
    assert aws.signals.calls == []


def test_slo_tools_are_bound_and_arns_are_masked(http, aws):
    aws.use(signals=shapes.FakeSignals(responses={"get_service_level_objective": {"Slo": {
        "Name": "order-api-availability", "Arn": shapes.arn_prefix() + ":slo/order-api-availability",
        "EvaluationType": "PeriodBased", "Goal": {"AttainmentGoal": 99.9, "WarningThreshold": 50.0}}}}))
    result, text = call(http, "list_slos", {"key_attributes": json.dumps({"Name": "order-api"})})
    assert result.get("isError") in (None, False), text
    assert "Service Level Objectives (2 total)" in text and "order-api-latency" in text
    assert "ARN: arn:aws:application-signals:us-east-1:<account>:slo/order-api-availability" in text
    assert tool_policy.find_identifiers(text) == []
    sent = aws.signals.calls[-1][1]
    assert sent["KeyAttributes"] == shapes.key_attributes("order-api") and sent["IncludeLinkedAccounts"] is False

    result, text = call(http, "get_slo", {"slo_id": "order-api-availability"})
    assert result.get("isError") in (None, False) and "Attainment Goal: 99.9%" in text
    assert shapes.ACCOUNT not in text and "<account>" in text
    assert aws.signals.data_calls() == ["get_service_level_objective"]


def test_group_dependencies_run_for_the_allowed_environment(http, aws):
    def dependencies(**kwargs):
        if kwargs["KeyAttributes"]["Name"] != "order-api":
            return {"ServiceDependencies": []}
        return {"ServiceDependencies": [
            {"OperationName": "POST /orders", "DependencyOperationName": "POST /payments",
             "DependencyKeyAttributes": shapes.key_attributes("payment-service")},
            {"OperationName": "POST /orders", "DependencyOperationName": "INSERT",
             "DependencyKeyAttributes": {"Type": "AWS::Resource", "ResourceType": "AWS::RDS::DBInstance",
                                         "Identifier": shapes.rds_host()}}]}

    aws.use(signals=shapes.FakeSignals(responses={"list_service_dependencies": dependencies}))
    result, text = call(http, "get_group_dependencies", {"group_name": ENV, **WINDOW})
    assert result.get("isError") in (None, False), text
    assert "Services in group: 3" in text and "order-api → payment-service" in text
    assert "2026-11-17 11:30 to 2026-11-17 12:00 UTC" in text
    assert "billing-api" not in text and tool_policy.find_identifiers(text) == []
    assert {c[1]["KeyAttributes"]["Name"] for c in aws.signals.calls if c[0] == "list_service_dependencies"} == set(
        shapes.SERVICES)

    # 허용 환경에 서비스가 없을 때 상위 도구는 계정 전체의 그룹 이름을 나열한다 → 그 목록은 내보내지 않는다
    rows = [row for row in shapes.services() if row["KeyAttributes"].get("Environment") != ENV]
    aws.use(signals=shapes.FakeSignals(rows=rows))
    result, text = call(http, "get_group_dependencies", {"group_name": ENV})
    assert result.get("isError") in (None, False)
    assert text.startswith("No services found in this group") and shapes.OTHER_ENVIRONMENT not in text
    assert "lambda:default" not in text and "Available ServiceGroups" not in text


# ───────────────────────────── 환경 설정 ─────────────────────────────

def test_region_is_required_and_appsignals_region_wins(monkeypatch):
    for name in ("APPSIGNALS_REGION", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit, match="refusing to fall back to us-east-1"):
        main.configure_environment()
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    assert main.configure_environment()["region"] == "eu-west-1"
    monkeypatch.setenv("APPSIGNALS_REGION", "ap-northeast-2")
    env = main.configure_environment()
    assert env["region"] == "ap-northeast-2"
    assert env["preset"] == {"APPSIGNALS_REGION": True, "AWS_REGION": True, "AWS_DEFAULT_REGION": True}
    import os
    assert os.environ["AWS_REGION"] == "ap-northeast-2"


def test_server_refuses_to_start_without_allowed_environments(monkeypatch):
    import os
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    for value in (None, "", " , "):
        if value is None:
            monkeypatch.delenv("APPSIGNALS_ALLOWED_ENVIRONMENTS", raising=False)
        else:
            monkeypatch.setenv("APPSIGNALS_ALLOWED_ENVIRONMENTS", value)
        with pytest.raises(SystemExit, match="APPSIGNALS_ALLOWED_ENVIRONMENTS is not set"):
            main.configure_environment()
        with pytest.raises(SystemExit, match="APPSIGNALS_ALLOWED_ENVIRONMENTS is not set"):
            main.build_server()  # 환경 확인이 상위 패키지 적용보다 먼저다
    monkeypatch.setenv("APPSIGNALS_ALLOWED_ENVIRONMENTS", "eks:*/shop")
    with pytest.raises(SystemExit, match="invalid environment value"):
        main.configure_environment()

    monkeypatch.setenv("APPSIGNALS_ALLOWED_ENVIRONMENTS", "eks:shop-cluster/shop, eks:shop-cluster/batch")
    monkeypatch.setenv("APPSIGNALS_ACCOUNT_ID", "not-an-account")
    with pytest.raises(SystemExit, match="APPSIGNALS_ACCOUNT_ID must be a 12-digit account id"):
        main.configure_environment()
    monkeypatch.setenv("APPSIGNALS_ACCOUNT_ID", shapes.ACCOUNT)
    monkeypatch.setenv("TZ", "Asia/Seoul")
    env = main.configure_environment()
    assert env["allowed_environments"] == ["eks:shop-cluster/shop", "eks:shop-cluster/batch"]
    assert env["account_id_set"] is True
    assert os.environ["TZ"] == "UTC" and time.tzname[0] == "UTC"  # 상위 패키지 import 전에 UTC 로 고정
    monkeypatch.delenv("APPSIGNALS_ACCOUNT_ID")
    assert main.configure_environment()["account_id_set"] is False
