"""
Application Signals 화면의 제어 요청 제외 시험 (appsignals_api.py). AWS 호출 없음, 합성 데이터.

예제 서비스의 장애 주입 스위치(GET /chaos, POST·DELETE /chaos/<name>)로 간 요청도 계측된다. 그 요청은 장애의 근거가
아니므로 오퍼레이션 표, 의존성·호출자 행, 트레이스 목록(건수 포함), 트레이스 한 건 어디에도 나오면 안 된다.
규칙은 에이전트 도구(ai-agent/appsignals-mcp/operation_filter.py)와 같아야 한다 — 마지막 시험이 두 구현을 대조한다.

  cd ai-agent/console && ../gateway/.venv/bin/python -m pytest -q tests/test_appsignals_control.py
"""

import copy
import json
import sys
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures_appsignals"))

import appsig_kit as kit  # noqa: E402

api_mod = kit.load_module("appsignals_api_control_test", "appsignals_api.py")

CHAOS = ("/chaos",)
# 예제 서비스가 실제로 만드는 이름의 모양: Flask 는 <name>, Express 는 :name, 다른 계측은 {name}
CONTROL_OPERATIONS = ["GET /chaos", "POST /chaos", "POST /chaos/:name", "DELETE /chaos/<name>", "POST /chaos/{name}"]
TRACE_CONTROL = "1-691bd0b0-c0dec0dec0dec0dec0dec0de"


def control_url(path="/chaos/mssql-blocking?duration=600"):
    """컨트롤러는 Pod 주소로 직접 부른다 (사설 주소는 저장소에 리터럴로 두지 않는다)."""
    return f"http://{kit.PRIVATE_IP}:8080{path}"


def clean(value) -> bool:
    """응답에 제어 요청이 어떤 모양으로도 없다."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return "chaos" not in text.lower()


def operation_item(name: str) -> dict:
    dims = [{"Name": "Environment", "Value": kit.ENV}, {"Name": "Service", "Value": "order-api"},
            {"Name": "Operation", "Value": name}]
    return {"Name": name, "MetricReferences": [
        {"Namespace": "ApplicationSignals", "MetricType": kind.upper(), "MetricName": kind, "Dimensions": dims}
        for kind in ("Latency", "Fault", "Error")]}


def control_summary(trace_id: str, offset: int, **changes) -> dict:
    """제어 요청의 TraceSummary (진입 구간 하나짜리). fixture 의 trace_summaries 와 같은 모양."""
    row = {"Id": trace_id, "StartOffsetSeconds": offset, "Duration": 9.5, "ResponseTime": 9.5, "HasFault": True,
           "HasError": False,
           "Http": {"HttpURL": control_url(), "HttpStatus": 500, "HttpMethod": "POST"},
           "Annotations": {"aws.local.operation": [{"AnnotationValue": {"StringValue": "POST /chaos/:name"}}]},
           "FaultRootCauses": [{"Services": [{"Name": "order-api", "EntityPath": [
               {"Name": "order-api", "Exceptions": []},
               {"Name": "request handler - /chaos/:name", "Exceptions": [{"Name": "Error", "Message": "boom"}]}]}]}]}
    row.update(changes)
    return row


def control_summaries() -> list:
    return [
        control_summary("1-691bd0b1-000000000000000000000001", -350),
        # URL 만 제어 경로 (대문자), annotation 없음
        control_summary("1-691bd0b2-000000000000000000000002", -340, Annotations={}, FaultRootCauses=[],
                        Http={"HttpURL": control_url("/CHAOS"), "HttpStatus": 200, "HttpMethod": "GET"}),
        # 오퍼레이션 annotation 만 제어 경로
        control_summary("1-691bd0b3-000000000000000000000003", -330, Http={}, FaultRootCauses=[], HasError=True,
                        Annotations={"aws.local.operation": [{"AnnotationValue": {"StringValue": "DELETE /chaos/<name>"}}]}),
        # 원인 경로의 구간 이름만 제어 경로
        control_summary("1-691bd0b4-000000000000000000000004", -320, Annotations={},
                        Http={"HttpURL": "http://order-api.shop.svc.cluster.local:8080/", "HttpMethod": "GET"}),
    ]


def control_documents(operation="POST /chaos/:name", url=None, annotated=True) -> list:
    """제어 요청 트레이스의 구간 문서: 이 클러스터의 environment annotation 을 가진 진입 구간 하나."""
    annotations = {"aws.local.environment": kit.ENV, "aws.local.service": "payment-service"}
    if annotated:
        annotations["aws.local.operation"] = operation
    return [{"id": "c000000000000001", "name": "payment-service", "start_time": 2000.0, "end_time": 2000.004,
             "trace_id": TRACE_CONTROL, "origin": "AWS::EKS::Container", "annotations": annotations,
             "http": {"request": {"method": operation.split(" ")[0], "url": url or control_url()},
                      "response": {"status": 200}},
             "subsegments": [{"id": "c000000000000002", "name": "middleware - jsonParser", "start_time": 2000.0,
                              "end_time": 2000.001}]}]


def make(data: dict, **kwargs):
    fakes = kit.clients(data)
    api = api_mod.AppSignalsApi(kit.FakeSession(**fakes), kit.REGION, kit.CLUSTER, kit.ACCOUNT,
                                kit.HERE / "app_services.json", **kwargs)
    api._clock = lambda: kit.NOW
    return api, fakes


def with_control_everywhere() -> dict:
    """fixture 에 제어 요청을 여러 모양으로 섞는다: 오퍼레이션, 의존성·호출자 행, 트레이스 요약."""
    data = kit.fixture()
    operations = data["list_service_operations"]["ServiceOperations"]
    # 목록 맨 앞에 둔다 (실제 API 는 이름순이라 DELETE /chaos…, GET /chaos 가 앞에 온다)
    data["list_service_operations"]["ServiceOperations"] = [operation_item(name) for name in CONTROL_OPERATIONS
                                                            if name != "POST /chaos/{name}"] + operations
    dependency = copy.deepcopy(data["list_service_dependencies"]["ServiceDependencies"][0])
    dependency["OperationName"] = "POST /chaos/:name"
    remote = copy.deepcopy(data["list_service_dependencies"]["ServiceDependencies"][0])
    remote["DependencyOperationName"] = "DELETE /chaos/<name>"
    data["list_service_dependencies"]["ServiceDependencies"] += [dependency, remote]
    dependent = copy.deepcopy(data["list_service_dependents"]["ServiceDependents"][0])
    dependent["OperationName"] = "GET /chaos"
    dependent["DependentKeyAttributes"]["Name"] = "chaos-controller"
    data["list_service_dependents"]["ServiceDependents"].append(dependent)
    data["trace_summaries"] = control_summaries()[:2] + data["trace_summaries"] + control_summaries()[2:]
    return data


# ───────────────────────────── 설정 ─────────────────────────────

def test_default_is_the_sample_control_path_and_the_constructor_stays_offline(monkeypatch):
    monkeypatch.delenv(api_mod.EXCLUDED_PATHS_ENV, raising=False)
    session = kit.FakeSession()            # 어떤 클라이언트를 만들어도 실패한다
    api = api_mod.AppSignalsApi(session, kit.REGION, kit.CLUSTER, kit.ACCOUNT, kit.HERE / "app_services.json")
    assert api.excluded_paths == ("/chaos",) == api_mod.DEFAULT_EXCLUDED_PATHS and session.created == []
    assert api_mod.EXCLUDED_PATHS_ENV == "APPSIGNALS_EXCLUDED_OPERATION_PATHS"


def test_setting_comes_from_the_environment_variable_and_bad_values_fall_back_to_the_default(monkeypatch):
    def configured(value):
        monkeypatch.setenv(api_mod.EXCLUDED_PATHS_ENV, value)
        return api_mod.AppSignalsApi(kit.FakeSession(), kit.REGION, kit.CLUSTER, kit.ACCOUNT, "x.json").excluded_paths

    assert configured("/chaos,/internal/admin/") == ("/chaos", "/internal/admin")
    assert configured("none") == () == configured(" NONE ")
    assert configured("") == ("/chaos",)
    # 형식이 틀린 값으로 제외가 꺼지지 않는다 (콘솔 시작도 막지 않는다)
    for bad in ("chaos", "/", "/*", '/x" OR fault', "/a b", ",".join(f"/p{i}" for i in range(9))):
        assert configured(bad) == ("/chaos",), bad
    # 인자로 준 값이 환경변수보다 먼저다
    monkeypatch.setenv(api_mod.EXCLUDED_PATHS_ENV, "none")
    api = api_mod.AppSignalsApi(kit.FakeSession(), kit.REGION, kit.CLUSTER, kit.ACCOUNT, "x.json",
                                excluded_paths="/ops")
    assert api.excluded_paths == ("/ops",)


@pytest.mark.parametrize("text", [
    *CONTROL_OPERATIONS, "/chaos", "DELETE /chaos/mysql-lock", "request handler - /chaos/:name",
    "http://payment-service:8080/chaos", "http://payment-service/chaos/app-cpu", "payment-service:8080/chaos",
    "<ip>:8080/chaos/x", "GET /chaos?verbose=1", "GET /CHAOS", "GET /%63haos", "GET //chaos",
    '{"Name": "GET /chaos"}', "the operation GET /chaos.",
])
def test_control_requests_are_recognised(text):
    assert api_mod.mentions_control(text, CHAOS) is True


@pytest.mark.parametrize("text", [
    "POST /orders", "GET /orders/<order_id>", "GET /products/{sku}", "GET /health", "InternalOperation",
    "GET /api/chaos", "GET /orders/chaos", "GET /chaos-monkey", "GET /chaosx", "/chaos.json", "chaos",
    "http://chaos:8080/orders", "http://shop.example.com/orders?next=/chaos", "eks:example-eks/shop", "",
    "request handler - /payments", None, 5, ["GET /chaos"],
])
def test_other_paths_and_words_are_left_alone(text):
    assert api_mod.mentions_control(text, CHAOS) is False


# ───────────────────────────── route 2: 오퍼레이션 표, 의존성, 호출자 ─────────────────────────────

def test_service_detail_never_lists_a_control_operation():
    api, fakes = make(with_control_everywhere())
    out = api.service("order-api", 60)
    assert out["errors"] == []
    assert [o["operation"] for o in out["operations"]] == ["GET /products/{sku}", "POST /orders", "GET /health"]
    assert clean(out)
    # 의존성·호출자: 제어 오퍼레이션에서 나간 호출, 제어 오퍼레이션을 부른 호출, 제어 오퍼레이션을 부른 호출자 모두 없다
    base = make(kit.fixture())[0].service("order-api", 60)
    assert out["dependencies"] == base["dependencies"] and len(out["dependencies"]) == 6
    assert [(d["remote_name"], d["operation"]) for d in out["dependents"]] == [("traffic-generator", "POST /orders")]
    assert out["map"] == base["map"]                  # 제어 요청의 호출자(chaos-controller)는 지도에도 없다
    assert {n["id"] for n in out["map"]["nodes"]} >= {"order-api", "payment-service", "traffic-generator"}
    assert {"from": "order-api", "to": "payment-service", "calls": 210, "fault": 7} in out["map"]["edges"]
    # 제어 오퍼레이션의 지표는 조회하지도 않는다
    queried = json.dumps([kwargs["MetricDataQueries"] for name, kwargs in fakes["cloudwatch"].calls], default=str)
    assert "POST /orders" in queried and clean(queried)


def test_service_detail_is_the_same_with_and_without_control_requests():
    """제외 사실이 응답에 남지 않는다: 제어 요청이 섞인 계정과 없는 계정의 응답이 같다."""
    plain = kit.fixture()
    plain["list_service_operations"]["ServiceOperations"] = [
        item for item in plain["list_service_operations"]["ServiceOperations"] if "/chaos" not in item["Name"]]
    assert make(with_control_everywhere())[0].service("order-api", 60) == make(plain)[0].service("order-api", 60)


def test_control_operations_do_not_use_up_the_operation_limit():
    data = kit.fixture()
    business = [operation_item(f"GET /items/{index:02d}") for index in range(api_mod.MAX_OPERATIONS)]
    data["list_service_operations"]["ServiceOperations"] = [operation_item(name) for name in CONTROL_OPERATIONS] + business
    out = make(data)[0].service("order-api", 60)
    assert len(out["operations"]) == api_mod.MAX_OPERATIONS == 40 and clean(out["operations"])
    assert {o["operation"] for o in out["operations"]} == {item["Name"] for item in business}


@pytest.mark.parametrize("scope, field, dimension", [
    ("list_service_dependencies", "DependencyOperationName", "RemoteOperation"),   # 제어 오퍼레이션을 부른 호출
    ("list_service_dependencies", "OperationName", "Operation"),                   # 제어 오퍼레이션에서 나간 호출
    ("list_service_dependents", "OperationName", "Operation"),                     # 제어 오퍼레이션을 부른 호출자
])
def test_rows_that_name_a_control_operation_only_in_their_metric_dimensions_are_dropped(scope, field, dimension):
    """이름 칸이 비어 있어도 지표 차원에 제어 경로가 있으면 그 행이다: 화면의 remote_operation 은 차원에서 채워지고
    지표도 그 차원으로 조회한다."""
    data = kit.fixture()
    rows = data[scope][next(iter(data[scope]))]
    row = copy.deepcopy(rows[0])
    row.pop(field, None)
    for reference in row["MetricReferences"]:
        dimensions = [d for d in reference["Dimensions"] if d["Name"] != dimension]
        reference["Dimensions"] = dimensions + [{"Name": dimension, "Value": "POST /chaos/:name"}]
    rows.append(row)
    api, fakes = make(data)
    out = api.service("order-api", 60)
    assert out["errors"] == [] and clean(out)
    assert out == make(kit.fixture())[0].service("order-api", 60)       # 그 행이 없는 계정과 같은 응답
    queried = json.dumps([kwargs["MetricDataQueries"] for name, kwargs in fakes["cloudwatch"].calls], default=str)
    assert "POST /orders" in queried and clean(queried)


def test_switched_off_exclusion_lists_control_operations_last():
    out = make(with_control_everywhere(), excluded_paths="none")[0].service("order-api", 60)
    names = [o["operation"] for o in out["operations"]]
    assert names[:2] == ["GET /products/{sku}", "POST /orders"]         # 업무 오퍼레이션이 앞, 프로브와 /chaos 는 뒤
    assert sorted(names[2:]) == sorted([*CONTROL_OPERATIONS, "GET /health"])


# ───────────────────────────── route 5: 트레이스 목록 ─────────────────────────────

def test_trace_list_and_counts_leave_control_requests_out():
    api, fakes = make(with_control_everywhere())
    out = api.traces("order-api", 30, "all")
    assert clean(out)
    assert [t["trace_id"][-4:] for t in out["traces"]] == ["4567", "2222", "aaaa", "bbbb"]
    # 제어 요청 4건(fault 4, error 1)은 건수에도 없다
    assert out["counts"] == {"scanned": 5, "fault": 2, "error": 1} and out["scan_complete"] is True
    assert out == make(kit.fixture())[0].traces("order-api", 30, "all")       # 제어 요청이 없는 계정과 같은 응답
    sent = {kwargs["FilterExpression"] for name, kwargs in fakes["xray"].calls}
    assert sent == {'service("order-api") AND annotation[aws.local.environment] = "eks:example-eks/shop" AND '
                    + " AND ".join(f'annotation[aws.local.operation] != "{method} /chaos"'
                                   for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"))}


def test_a_window_with_only_control_requests_is_an_empty_list():
    data = kit.fixture()
    data["trace_summaries"] = control_summaries()
    out = make(data)[0].traces("order-api", 30, "fault")
    assert out["traces"] == [] and out["counts"] == {"scanned": 0, "fault": 0, "error": 0} and clean(out)


def test_control_requests_do_not_use_up_the_scan_limit():
    control = [control_summary(f"1-691bd0c0-{index:024x}", -100) for index in range(api_mod.TRACE_SCAN_LIMIT + 50)]
    data = kit.fixture()
    data["trace_summaries"] = control + data["trace_summaries"]
    out = make(data)[0].traces("order-api", 30, "all")
    assert out["scan_complete"] is True and out["counts"]["scanned"] == 5


def test_switched_off_exclusion_sends_the_plain_expression_and_keeps_the_traces():
    api, fakes = make(with_control_everywhere(), excluded_paths="none")
    out = api.traces("order-api", 30, "all")
    assert out["counts"]["scanned"] == 9 and not clean(out)
    assert {kwargs["FilterExpression"] for name, kwargs in fakes["xray"].calls} == {
        'service("order-api") AND annotation[aws.local.environment] = "eks:example-eks/shop"'}


# ───────────────────────────── route 6: 트레이스 한 건 ─────────────────────────────

@pytest.mark.parametrize("documents", [
    control_documents(),
    control_documents("GET /chaos", control_url("/chaos")),
    control_documents("DELETE /chaos/<name>", "http://order-api:8080/"),            # 오퍼레이션 annotation 만
    control_documents("UnmappedOperation", control_url("/Chaos/app-cpu")),          # URL 만 (대문자)
    control_documents("POST /orders", "http://order-api:8080/orders")[:1] + [       # 두 번째 구간이 제어 요청
        {"id": "c000000000000009", "name": "payment-service", "parent_id": "c000000000000001", "start_time": 2000.001,
         "end_time": 2000.002, "annotations": {"aws.local.operation": "POST /chaos/:name"}}],
    [{**control_documents("InternalOperation", "http://order-api:8080/")[0], "subsegments": [   # 하위 구간 이름만
        {"id": "c000000000000003", "name": "request handler - /chaos/:name", "start_time": 2000.0, "end_time": 2000.001}]}],
], ids=["post", "status", "annotation-only", "url-only", "second-segment", "subsegment-name"])
def test_a_control_trace_is_not_returned_even_when_opened_by_id(documents):
    data = kit.fixture()
    api, fakes = make(data)
    fakes["xray"].handlers["batch_get_traces"] = kit.trace_response(data, TRACE_CONTROL, documents)
    assert api_mod.trace_environment_ok(documents, api.environment_prefix)      # 환경 때문에 거부되는 것이 아니다
    assert api.trace(TRACE_CONTROL) is None                                    # route 가 404 로 답한다
    # 같은 문서를 제외 없이 열면 보인다 (시험이 실제로 제외 규칙을 보고 있다)
    shown, fakes = make(data, excluded_paths="none")
    fakes["xray"].handlers["batch_get_traces"] = kit.trace_response(data, TRACE_CONTROL, documents)
    assert shown.trace(TRACE_CONTROL)["trace_id"] == TRACE_CONTROL


def test_business_trace_is_returned_unchanged():
    api, _ = make(with_control_everywhere())
    out = api.trace(kit.TRACE_ID)
    assert out == make(kit.fixture(), excluded_paths="none")[0].trace(kit.TRACE_ID)
    assert len(out["spans"]) == 8 and out["spans"][0]["name"] == "POST /orders" and clean(out)


# ───────────────────────────── 모든 응답 ─────────────────────────────

def test_no_response_of_the_page_shows_a_control_request():
    data = with_control_everywhere()
    raw = json.dumps(data)
    assert raw.lower().count("/chaos") >= 12                      # 입력에는 제어 요청이 여러 모양으로 들어 있다
    api, fakes = make(data)
    responses = {"overview": api.overview(60, True), "service": api.service("order-api", 60),
                 "slos": api.slos(), "traces": api.traces("order-api", 30, "all"),
                 "traces_fault": api.traces("order-api", 30, "fault"), "trace": api.trace(kit.TRACE_ID)}
    for name, response in responses.items():
        assert response is not None and clean(response), name
        assert kit.leaks(response) == [], name
    fakes["xray"].handlers["batch_get_traces"] = kit.trace_response(data, TRACE_CONTROL, control_documents())
    assert api.trace(TRACE_CONTROL) is None


# ───────────────────────────── 에이전트 도구와 같은 규칙 ─────────────────────────────

def test_rule_is_the_same_as_the_agent_tools():
    """콘솔은 appsignals-mcp 를 import 하지 않고 식을 옮겨 두었다. 두 구현의 판정·설정 해석·필터식 조건이 같아야 한다."""
    source = CONSOLE.parent / "appsignals-mcp" / "operation_filter.py"
    if not source.exists():
        pytest.skip("appsignals-mcp 가 없는 배치 (호스트 묶음)")
    reference = kit.load_module("operation_filter_reference", str(source))
    assert api_mod.EXCLUDED_PATHS_ENV == reference.ENV_EXCLUDED_OPERATION_PATHS
    assert api_mod.DEFAULT_EXCLUDED_PATHS == reference.DEFAULT_EXCLUDED_PATHS
    assert api_mod.MAX_EXCLUDED_PATHS == reference.MAX_PREFIXES
    for setting in (None, "", "/chaos", " /internal/admin/ , /chaos ,/chaos, /a//b ", "none", "NONE", "/v1.2/_ops-x",
                    ",".join(f"/p{i}" for i in range(8))):
        rule = reference.OperationExclusion.from_setting(setting)
        assert api_mod.parse_excluded_paths(setting) == rule.prefixes, setting
        assert api_mod.control_filter_clauses(rule.prefixes) == rule.filter_clauses(), setting
    # 도구는 잘못된 값이면 시작하지 않고, 콘솔은 기본값으로 돌아간다. 둘 다 제외가 꺼지지는 않는다
    for bad in ("chaos", "/", "//", "/*", "/a b", "/" + "a" * 64, ",".join(f"/p{i}" for i in range(9))):
        with pytest.raises(reference.ExclusionConfigError):
            reference.OperationExclusion.from_setting(bad)
        assert api_mod.parse_excluded_paths(bad) == ("/chaos",), bad
    texts = [
        *CONTROL_OPERATIONS, "/chaos", "/chaos/", "DELETE /chaos/mysql-lock", "request handler - /chaos/:name",
        "http://payment-service:8080/chaos", "http://payment-service/chaos/app-cpu", "payment-service:8080/chaos",
        "<ip>:8080/chaos/x", "https://shop.example.com/chaos?x=1", "GET /chaos?verbose=1", "/chaos#top", "/chaos;v=1",
        "GET /CHAOS", "GET /Chaos/Name", "GET /%63haos", "GET /chaos%2Fmysql-lock", "GET //chaos",
        '{"operation":"GET /chaos","total_requests":83}', '{\\"operation\\":\\"POST /chaos/:name\\"}',
        "the operation GET /chaos.", "(POST /chaos/:name)", "route=/chaos/<name>", "a\nGET /chaos\nb",
        "POST /orders", "GET /orders/<order_id>", "GET /health", "InternalOperation", "GET /api/chaos",
        "GET /orders/chaos", "GET /chaos-monkey", "GET /chaosx", "GET /chaos_engineering", "/chaos.json", "chaos",
        "the chaos scenario", "http://chaos:8080/orders", "http://chaos.example.com/orders",
        "http://shop.example.com/orders?next=/chaos", "application/chaos", "eks:shop-cluster/shop",
        "https://shop.example.com/api/chaos", "", "no slash here", "request handler - /payments",
        "inventory|shop-db.cluster.rds|5432", "payment-service:8080", "POST /internal/admin/reload", "GET /a/b/c",
        json.dumps(with_control_everywhere()["trace_summaries"]), json.dumps(kit.fixture()["trace_documents"]),
        json.dumps(control_documents()),
    ]
    for prefixes in (("/chaos",), ("/internal/admin", "/chaos", "/a/b"), ()):
        rule = reference.OperationExclusion(prefixes)
        for text in texts:
            assert api_mod.mentions_control(text, prefixes) is rule.matches(text), (prefixes, text[:80])
    assert sum(api_mod.mentions_control(text, CHAOS) for text in texts) >= 25    # 표에 양쪽 경우가 모두 있다
