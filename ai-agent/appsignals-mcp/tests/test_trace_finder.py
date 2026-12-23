"""보조 도구 find_traces 시험: 인자 검증, 필터식, 페이지 처리, 결과 모양. 가짜 X-Ray 클라이언트 사용."""

import json
from datetime import datetime, timedelta, timezone

import pytest

import trace_finder as tf

NOW = datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc)


class FakeXRay:
    """get_trace_summaries 만 있는 가짜 클라이언트. pages 를 차례로 돌려주고 요청을 기록한다."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    def get_trace_summaries(self, **kwargs):
        self.requests.append(kwargs)
        index = len(self.requests) - 1
        page = {"TraceSummaries": list(self.pages[index])}
        if index + 1 < len(self.pages):
            page["NextToken"] = f"token-{index + 1}"
        return page


def summary(n, *, rt=0.1, fault=False, error=False, throttle=False, **extra):
    base = {
        "Id": f"1-6af6f319-{n:024x}",
        "StartTime": datetime(2026, 11, 17, 11, 40, n % 60, tzinfo=timezone(timedelta(hours=9))),
        "Duration": rt, "ResponseTime": rt, "HasFault": fault, "HasError": error, "HasThrottle": throttle,
        "IsPartial": False,
        "Http": {"HttpURL": "http://orders.internal:8080/orders", "HttpStatus": 500 if fault else 200,
                 "HttpMethod": "POST", "UserAgent": "curl", "ClientIp": "198.51.100.9"},
        "Annotations": {"aws.local.operation": [{"AnnotationValue": {"StringValue": "POST /orders"}}],
                        "aws.local.service": [{"AnnotationValue": {"StringValue": "order-api"}}]},
        "Users": [{"UserName": "someone"}],
        "ServiceIds": [{"Name": "order-api", "Type": "client"},
                       {"Name": "order-api", "Type": "AWS::EKS::Container"},
                       {"Name": "payments", "Type": "remote"}],
        "EntryPoint": {"Name": "order-api", "Type": "AWS::EKS::Container"},
        "InstanceIds": [{"Id": "i-0123456789abcdef0"}],
        "FaultRootCauses": [], "ErrorRootCauses": [], "ResponseTimeRootCauses": [],
    }
    base.update(extra)
    return base


def call(xray, **kwargs):
    kwargs.setdefault("service_name", "order-api")
    return json.loads(tf.find_traces(xray, now=NOW, **kwargs))


# ───────────────────────────── 인자 검증 ─────────────────────────────

@pytest.mark.parametrize("kwargs, message", [
    ({"service_name": ""}, "service_name is required"),
    ({"service_name": None}, "service_name is required"),
    ({"service_name": 'a" OR fault'}, "service_name may only contain"),
    ({"service_name": "a\\b"}, "service_name may only contain"),
    ({"service_name": "a\nb"}, "service_name may only contain"),
    ({"service_name": "x" * 256}, "service_name may only contain"),
    ({"environment": 'eks:c/ns" OR service("x")'}, "environment may only contain"),
    ({"has_fault": "true"}, "has_fault must be true or false"),
    ({"has_error": 1}, "has_error must be true or false"),
    ({"min_response_time_seconds": -1}, "between 0 and 900"),
    ({"min_response_time_seconds": "2"}, "must be a number"),
    ({"min_response_time_seconds": float("nan")}, "must be a number"),
    ({"max_results": 0}, "between 1 and 30"),
    ({"max_results": 31}, "between 1 and 30"),
    ({"max_results": 2.5}, "must be an integer"),
    ({"max_results": True}, "must be a number"),
    ({"start_time": "yesterday"}, "start_time must be ISO-8601, 'YYYY-MM-DD HH:MM:SS' \\(UTC\\) or unix seconds"),
    ({"start_time": "2026-11-17 12:00:00", "end_time": "2026-11-17 11:00:00"}, "end_time must be greater"),
    ({"start_time": "2026-11-15 11:59:59", "end_time": "2026-11-16 12:00:00"}, "longer than 24 hours"),
])
def test_invalid_arguments_are_rejected_before_any_aws_call(kwargs, message):
    xray = FakeXRay([[]])
    with pytest.raises(tf.InvalidArgument, match=message) as info:
        call(xray, **kwargs)
    assert xray.requests == []
    assert info.value.tool_message.startswith("Invalid argument: ")


def test_default_window_is_the_last_30_minutes():
    xray = FakeXRay([[]])
    out = call(xray)
    assert xray.requests[0]["StartTime"] == NOW - timedelta(minutes=30)
    assert xray.requests[0]["EndTime"] == NOW
    assert xray.requests[0]["Sampling"] is False
    assert out["window_utc"] == {"start": "2026-11-17T11:30:00Z", "end": "2026-11-17T12:00:00Z"}


@pytest.mark.parametrize("value, expected", [
    ("2026-11-13 11:00:00", datetime(2026, 11, 13, 11, 0, tzinfo=timezone.utc)),
    ("2026-11-13T11:00:00Z", datetime(2026, 11, 13, 11, 0, tzinfo=timezone.utc)),
    ("2026-11-13T20:00:00+09:00", datetime(2026, 11, 13, 11, 0, tzinfo=timezone.utc)),
    ("1794567600", datetime.fromtimestamp(1794567600, tz=timezone.utc)),
    (1794567600, datetime.fromtimestamp(1794567600, tz=timezone.utc)),
    ("", None), (None, None),
])
def test_parse_time_formats(value, expected):
    assert tf.parse_time("start_time", value) == expected


def test_explicit_24_hour_window_is_allowed():
    xray = FakeXRay([[]])
    call(xray, start_time="2026-11-16 12:00:00", end_time="2026-11-17 12:00:00")
    assert xray.requests[0]["EndTime"] - xray.requests[0]["StartTime"] == timedelta(hours=24)


# ───────────────────────────── 필터식 ─────────────────────────────

@pytest.mark.parametrize("kwargs, expected", [
    ({}, 'service("order-api")'),
    ({"has_fault": True}, 'service("order-api") { fault }'),
    ({"has_error": True}, 'service("order-api") { error }'),
    ({"has_fault": True, "has_error": True}, 'service("order-api") { (fault OR error) }'),
    ({"min_response_time_seconds": 1.5}, 'service("order-api") { responsetime >= 1.5 }'),
    # 지수 표기(1e-05)는 X-Ray 가 거부한다 → 고정 소수점. 1마이크로초 미만은 조건 없음
    ({"min_response_time_seconds": 0.00001}, 'service("order-api") { responsetime >= 0.00001 }'),
    ({"min_response_time_seconds": 900}, 'service("order-api") { responsetime >= 900 }'),
    ({"min_response_time_seconds": 1e-9}, 'service("order-api")'),
    ({"has_fault": True, "min_response_time_seconds": 1e-9}, 'service("order-api") { fault }'),
    ({"has_fault": True, "min_response_time_seconds": 2},
     'service("order-api") { fault AND responsetime >= 2 }'),
    ({"environment": "eks:shop-cluster/shop"},
     'service("order-api") AND annotation[aws.local.environment] = "eks:shop-cluster/shop"'),
    ({"environment": "eks:c/ns", "has_fault": True, "has_error": True, "min_response_time_seconds": 0.25},
     'service("order-api") { (fault OR error) AND responsetime >= 0.25 } '
     'AND annotation[aws.local.environment] = "eks:c/ns"'),
])
def test_filter_expression(kwargs, expected):
    xray = FakeXRay([[]])
    out = call(xray, **kwargs)
    assert xray.requests[0]["FilterExpression"] == expected == out["filter_expression"]


# ───────────────────────────── 페이지 처리 ─────────────────────────────

def test_follows_next_token_through_empty_pages():
    xray = FakeXRay([[], [], [summary(1)], [], [summary(2)]])
    out = call(xray)
    assert len(xray.requests) == 5
    assert [r.get("NextToken") for r in xray.requests] == [None, "token-1", "token-2", "token-3", "token-4"]
    assert out["matched_traces_scanned"] == 2 and out["scan_complete"] is True


def test_stops_at_the_page_limit_and_says_so():
    xray = FakeXRay([[]] * (tf.MAX_PAGES + 5))
    out = call(xray)
    assert len(xray.requests) == tf.MAX_PAGES
    assert out["scan_complete"] is False and "stopped early" in out["note"]


def test_stops_at_the_scan_limit():
    xray = FakeXRay([[summary(i) for i in range(300)]] * 5)
    out = call(xray, max_results=5)
    assert len(xray.requests) == 2 and out["matched_traces_scanned"] == 600
    assert out["scan_complete"] is False and out["returned"] == 5


def test_stops_at_the_deadline():
    ticks = iter([0.0, 10.0, 30.0, 40.0])
    xray = FakeXRay([[summary(1)], [summary(2)], [summary(3)], [summary(4)]])
    out = json.loads(tf.find_traces(xray, service_name="order-api", now=NOW, clock=lambda: next(ticks)))
    assert len(xray.requests) == 2 and out["scan_complete"] is False


# ───────────────────────────── 결과 모양 ─────────────────────────────

def test_empty_result_explains_what_to_try():
    out = call(FakeXRay([[]]))
    assert out["traces"] == [] and out["returned"] == 0 and out["matched_traces_scanned"] == 0
    assert "No trace matched" in out["note"] and "list_monitored_services" in out["note"]


def test_ranks_fault_error_throttle_then_slowest_and_limits_the_count():
    items = [summary(1, rt=0.2), summary(2, rt=9.0), summary(3, rt=0.1, error=True),
             summary(4, rt=0.1, fault=True), summary(5, rt=0.3, throttle=True), summary(6, rt=5.0, fault=True)]
    out = call(FakeXRay([items[:3], items[3:]]), max_results=5)
    ids = [int(t["trace_id"].rsplit("-", 1)[1], 16) for t in out["traces"]]
    assert ids == [6, 4, 3, 5, 2]
    assert out["matched_counts"] == {"fault": 2, "error": 1, "throttle": 1}
    assert out["matched_traces_scanned"] == 6 and out["returned"] == 5


def test_summary_is_compact_and_drops_noise():
    root = [{"Services": [{"Name": "payments", "EntityPath": [
        {"Name": "order-api"}, {"Name": "payments", "Exceptions": [
            {"Name": "TimeoutError", "Message": "upstream timed out " + "x" * 600}]}]}]}]
    slow = [{"Services": [{"Name": "order-api", "EntityPath": [{"Name": "order-api"}, {"Name": "mysql"}]}]}]
    out = call(FakeXRay([[summary(7, rt=2.5, fault=True, FaultRootCauses=root, ResponseTimeRootCauses=slow,
                                  IsPartial=True)]]))
    trace = out["traces"][0]
    assert trace["trace_id"] == f"1-6af6f319-{7:024x}"
    assert trace["start_time"] == "2026-11-17T02:40:07Z"  # +09:00 → UTC
    assert trace["fault"] is True and trace["error"] is False and trace["partial"] is True
    assert trace["response_time_s"] == 2.5
    assert trace["http"] == {"method": "POST", "status": 500, "url": "http://orders.internal:8080/orders"}
    assert trace["entry_point"] == "order-api" and trace["operations"] == ["POST /orders"]
    assert trace["services"] == ["order-api (AWS::EKS::Container)", "payments (remote)"]  # client 노드 제외
    assert trace["fault_root_cause"]["service"] == "payments"
    assert trace["fault_root_cause"]["path"] == "order-api > payments"
    assert trace["fault_root_cause"]["exception"].startswith("TimeoutError: upstream timed out")
    assert len(trace["fault_root_cause"]["exception"]) <= 300
    assert trace["slow_root_cause"] == {"service": "order-api", "path": "order-api > mysql"}
    text = json.dumps(trace)
    for noise in ("someone", "curl", "198.51.100.9", "i-0123456789abcdef0", "Annotations"):
        assert noise not in text


def test_at_most_30_summaries_and_valid_json_within_the_size_limit():
    long_url = "http://orders.internal:8080/" + "p" * 400
    items = [summary(i, rt=i / 10, Http={"HttpURL": long_url, "HttpStatus": 200, "HttpMethod": "GET"})
             for i in range(200)]
    text = tf.find_traces(FakeXRay([items]), service_name="order-api", max_results=30, now=NOW)
    out = json.loads(text)
    assert len(text) <= tf.DEFAULT_LIMIT_CHARS
    assert out["matched_traces_scanned"] == 200
    assert 0 < out["returned"] == len(out["traces"]) < 30
    assert out["omitted_for_size"] == 30 - out["returned"]
    assert out["traces"][0]["response_time_s"] == 19.9  # 가장 느린 것부터 남는다

    small = json.loads(tf.find_traces(FakeXRay([[summary(i) for i in range(200)]]), service_name="order-api",
                                      max_results=30, now=NOW, limit_chars=100000))
    assert small["returned"] == 30 and "omitted_for_size" not in small


def test_environment_is_echoed():
    assert call(FakeXRay([[]]), environment="eks:c/ns")["environment"] == "eks:c/ns"
    assert "environment" not in call(FakeXRay([[]]))


# ───────────────────────────── 결과 계약: 키 순서, 전체 요약, 미리보기 ─────────────────────────────

def cause(*services):
    """RootCauses 한 건. services: (서비스 이름, [엔터티 이름…], 마지막 엔터티의 (예외 이름, 메시지) 또는 None)."""
    out = []
    for name, entities, exception in services:
        path = [{"Name": entity, "Exceptions": []} for entity in entities]
        if exception:
            path[-1]["Exceptions"] = [{"Name": exception[0], "Message": exception[1]}]
        out.append({"Name": name, "EntityPath": path})
    return [{"Services": out, "ClientImpacting": True}]


def test_result_keys_follow_the_contract_order_and_json_is_compact():
    assert tf.RESULT_KEY_ORDER == (
        "service_name", "environment", "window_utc", "matched_traces_scanned", "scan_complete", "matched_counts",
        "response_time_s", "root_cause_summary", "returned", "traces", "omitted_for_size", "order", "note",
        "filter_expression")
    long_url = "http://orders.internal:8080/" + "p" * 400
    items = [summary(i, rt=i / 10, Http={"HttpURL": long_url, "HttpStatus": 200, "HttpMethod": "GET"})
             for i in range(60)]
    text = tf.find_traces(FakeXRay([items]), service_name="order-api", environment="eks:c/ns", max_results=30,
                          now=NOW)
    out = json.loads(text)
    assert tuple(out) == tf.RESULT_KEY_ORDER  # environment 와 omitted_for_size 가 모두 있는 경우
    assert text == json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    assert text.endswith('"filter_expression":"service(\\"order-api\\") AND annotation[aws.local.environment] '
                         '= \\"eks:c/ns\\""}')
    assert list(out["window_utc"]) == ["start", "end"]
    assert list(out["matched_counts"]) == ["fault", "error", "throttle"]
    assert list(out["response_time_s"]) == ["p50", "p95", "max"]
    assert list(out["traces"][0])[:7] == ["trace_id", "start_time", "response_time_s", "duration_s", "fault",
                                          "error", "throttle"]

    plain = json.loads(tf.find_traces(FakeXRay([[summary(1)]]), service_name="order-api", now=NOW))
    assert tuple(plain) == tuple(k for k in tf.RESULT_KEY_ORDER if k not in ("environment", "omitted_for_size"))


def test_response_time_statistics_cover_all_scanned_traces():
    items = [summary(i, rt=float(i)) for i in range(1, 101)]  # 1..100 초
    out = call(FakeXRay([items[:50], items[50:]]), max_results=3)
    assert out["matched_traces_scanned"] == 100 and out["returned"] == 3
    assert out["response_time_s"] == {"p50": 50.0, "p95": 95.0, "max": 100.0}
    assert call(FakeXRay([[summary(1, rt=0.1234567)]]))["response_time_s"] == {"p50": 0.123, "p95": 0.123,
                                                                             "max": 0.123}
    assert call(FakeXRay([[]]))["response_time_s"] == {"p50": None, "p95": None, "max": None}
    assert tf.response_time_stats([{"ResponseTime": None}, {"ResponseTime": True}, {}]) == {
        "p50": None, "p95": None, "max": None}


def test_root_cause_summary_groups_all_scanned_traces_not_only_the_returned_ones():
    timeout = cause(("payment-service", ["payment-service", "mssql"], ("OperationalError", "timed out")))
    lock = cause(("order-api", ["order-api", "mysql"], ("OperationalError", "(1205) Lock wait timeout exceeded")))
    slow = cause(("inventory-service", ["inventory-service"], None))
    not_found = cause(("order-api", ["order-api"], ("NotFound", "no such order")))
    items = ([summary(i, rt=5.0, fault=True, FaultRootCauses=timeout) for i in range(40)]
             + [summary(100 + i, rt=3.0, fault=True, FaultRootCauses=lock) for i in range(7)]
             + [summary(200 + i, rt=2.0, ResponseTimeRootCauses=slow) for i in range(7)]
             + [summary(300 + i, rt=0.1, error=True, ErrorRootCauses=not_found) for i in range(2)]
             + [summary(400 + i, rt=0.1) for i in range(20)])
    out = call(FakeXRay([items]), max_results=2)
    assert out["returned"] == 2 and out["matched_traces_scanned"] == 76
    assert out["root_cause_summary"] == [
        {"kind": "fault", "service": "payment-service", "path": "payment-service > mssql",
         "exception": "OperationalError: timed out", "traces": 40},
        # 같은 수면 fault → error → slow 순
        {"kind": "fault", "service": "order-api", "path": "order-api > mysql",
         "exception": "OperationalError: (1205) Lock wait timeout exceeded", "traces": 7},
        {"kind": "slow", "service": "inventory-service", "path": "inventory-service", "exception": "", "traces": 7},
    ]
    assert call(FakeXRay([[summary(1)]]))["root_cause_summary"] == []
    # 한 trace 가 fault 와 slow 원인을 함께 가지면 두 묶음에 모두 센다
    both = call(FakeXRay([[summary(1, fault=True, FaultRootCauses=timeout, ResponseTimeRootCauses=slow)]]))
    assert [(g["kind"], g["traces"]) for g in both["root_cause_summary"]] == [("fault", 1), ("slow", 1)]


def test_root_cause_of_a_chain_ends_at_the_last_service():
    """원인에 서비스가 여러 개면 경로를 잇고, 마지막 서비스와 가장 깊은 예외를 쓴다."""
    chain = cause(("order-api", ["order-api", "payment-service"], None),
                  ("payment-service", ["payment-service", "payments-db"], ("OperationalError", "timed out")))
    trace = call(FakeXRay([[summary(1, fault=True, FaultRootCauses=chain)]]))
    assert trace["traces"][0]["fault_root_cause"] == {
        "service": "payment-service", "path": "order-api > payment-service > payments-db",
        "exception": "OperationalError: timed out"}
    assert trace["root_cause_summary"] == [{"kind": "fault", "service": "payment-service",
                                            "path": "order-api > payment-service > payments-db",
                                            "exception": "OperationalError: timed out", "traces": 1}]
    # 엔터티 경로가 없는 서비스 하나: path 를 만들지 않는다 (요약에서는 빈 문자열)
    bare = call(FakeXRay([[summary(2, fault=True, FaultRootCauses=[{"Services": [{"Name": "order-api"}]}])]]))
    assert bare["traces"][0]["fault_root_cause"] == {"service": "order-api"}
    assert bare["root_cause_summary"][0] == {"kind": "fault", "service": "order-api", "path": "", "exception": "",
                                             "traces": 1}
    assert tf._root_cause([{"Services": []}, {}]) is None and tf._root_cause(None) is None


def preview_of(text):
    """Harness hook 이 PROGRESS 행에 남기고 워크플로 검증 세션이 앞 1,200자를 받는 글 (hook.py 의 _short 와 같은 직렬화)."""
    return json.dumps({"status": "success", "toolUseId": "tooluse_" + "x" * 22, "content": [{"text": text}]},
                      ensure_ascii=False)


def three_long_causes(extra=""):
    items = []
    for index, kind in enumerate(("FaultRootCauses", "FaultRootCauses", "ResponseTimeRootCauses")):
        path = ["order-api", f"payment-service-{index}-" + "p" * 60, f"dependency-{index}-" + "d" * 70]
        root = cause(("payment-service", path, (f"OperationalError{index}", extra + "m" * 300)))
        items += [summary(index * 10 + n, rt=5.0, fault=kind.startswith("Fault"), **{kind: root})
                  for n in range(3 - index)]
    return items


@pytest.mark.parametrize("extra", ["", 'said "no" at C:\\\\data\\\\x: ', "한글 오류 메시지 "])
def test_root_cause_summary_ends_inside_the_preview_the_verifier_receives(extra):
    environment = "eks:recording-style-cluster/shop"
    text = tf.find_traces(FakeXRay([three_long_causes(extra)]), service_name="order-api", environment=environment,
                          has_fault=True, max_results=5, now=NOW)
    out = json.loads(text)
    groups = out["root_cause_summary"]
    assert len(groups) == 3 and [g["traces"] for g in groups] == [3, 2, 1]
    for group in groups:
        assert list(group) == ["kind", "service", "path", "exception", "traces"]
        assert tf.SUMMARY_TEXT_FLOOR <= len(group["path"]) <= 80 and len(group["exception"]) <= 80
        assert group["path"].startswith("...") and group["path"].endswith("d")       # 경로는 뒤쪽을 남긴다
        assert group["exception"].startswith("OperationalError") and group["exception"].endswith("...")
    preview = preview_of(text)
    assert preview.startswith('{"status": "success", "toolUseId": "tooluse_') and tf.PREVIEW_PREFIX_CHARS == 91
    end = preview.index('],\\"returned\\":')  # root_cause_summary 의 닫는 대괄호
    assert end <= 1100 == tf.PREVIEW_SUMMARY_END
    assert end == tf.summary_end_in_preview(text)
    visible = preview[:1200]
    assert '\\"root_cause_summary\\":[' in visible and '],\\"returned\\":' in visible
    assert '\\"response_time_s\\":{\\"p50\\":5.0' in visible


def test_three_full_length_groups_do_not_fit_without_shortening(monkeypatch):
    """path 80자 + exception 80자짜리 세 묶음은 1,100 을 넘는다 → 래퍼가 더 줄인다는 것을 수치로 남긴다."""
    monkeypatch.setattr(tf, "PREVIEW_SUMMARY_END", 10 ** 6)
    text = tf.find_traces(FakeXRay([three_long_causes()]), service_name="order-api",
                          environment="eks:recording-style-cluster/shop", has_fault=True, max_results=5, now=NOW)
    groups = json.loads(text)["root_cause_summary"]
    assert all(len(g["path"]) == 80 and len(g["exception"]) == 80 for g in groups)
    assert tf.summary_end_in_preview(text) > 1100


def test_short_groups_are_left_alone_and_unfittable_ones_stop_at_the_floor():
    short = cause(("payment-service", ["order-api", "payment-service"], ("TimeoutError", "upstream timed out")))
    out = call(FakeXRay([[summary(1, fault=True, FaultRootCauses=short)]]), environment="eks:c/ns")
    assert out["root_cause_summary"][0]["path"] == "order-api > payment-service"
    assert out["root_cause_summary"][0]["exception"] == "TimeoutError: upstream timed out"
    # 서비스 이름이 아주 길면 미리보기에 맞출 수 없다. 하한까지만 줄이고 결과는 그대로 유효하다
    text = tf.find_traces(FakeXRay([three_long_causes()]), service_name="s" * 255, environment="e" * 255, now=NOW)
    groups = json.loads(text)["root_cause_summary"]
    assert all(len(g["path"]) == tf.SUMMARY_TEXT_FLOOR == len(g["exception"]) for g in groups)
    assert tf.summary_end_in_preview(text) > 1100
    assert tf.summary_end_in_preview('{"service_name":"x"}') is None


def test_fixture_summaries_give_the_expected_summary():
    import shapes
    xray = shapes.FakeXRay()
    out = json.loads(tf.find_traces(xray, service_name="order-api", environment=shapes.ENVIRONMENT, now=NOW))
    assert out["matched_traces_scanned"] == 5 and out["matched_counts"] == {"fault": 2, "error": 1, "throttle": 0}
    assert out["response_time_s"] == {"p50": 2.4, "p95": 5.2, "max": 5.2}
    fault, error, slow = out["root_cause_summary"]
    assert (fault["kind"], fault["service"], fault["traces"]) == ("fault", "payment-service", 2)
    # 경로는 80자를 넘으면 뒤쪽(원인에 가까운 쪽)을 남긴다
    assert fault["path"].startswith("...") and len(fault["path"]) == 80
    assert fault["path"].endswith(f"payment-service > {shapes.rds_host()}")
    assert fault["exception"].startswith("OperationalError: (20003) Adaptive Server connection timed out")
    assert error == {"kind": "error", "service": "order-api", "path": "order-api",
                     "exception": "NotFound: order not found", "traces": 1}
    assert slow == {"kind": "slow", "service": "inventory-service",
                    "path": f"inventory-service > {shapes.private_ip()}:8080", "exception": "", "traces": 1}
    assert [t["trace_id"][-1] for t in out["traces"]] == ["1", "2", "3", "4", "5"]
    assert tf.summary_end_in_preview(tf.find_traces(xray, service_name="order-api", now=NOW)) <= 1100

    # scrub 을 주면 자르기 전에 적용한다 → 가린 뒤의 글이 80자 안에 온전히 들어간다
    import tool_policy
    scrubbed = json.loads(tf.find_traces(xray, service_name="order-api", environment=shapes.ENVIRONMENT, now=NOW,
                                         scrub=tool_policy.redact))
    fault, _, slow = scrubbed["root_cause_summary"]
    assert fault["path"] == "order-api > payment-service > shop-payments.rds"
    assert fault["exception"] == ("OperationalError: (20003) Adaptive Server connection timed out "
                                  "(shop-payments...")  # 가린 뒤에도 80자를 넘는 부분은 자른다
    assert tool_policy.find_identifiers(json.dumps(scrubbed["root_cause_summary"])) == []
    assert slow["path"] == "inventory-service > <ip>:8080"
    assert scrubbed["traces"][0]["fault_root_cause"]["path"] == "order-api > payment-service > shop-payments.rds"
    assert scrubbed["traces"][0]["http"]["url"] == "http://<ip>:8080/orders"  # URL 도 자르기 전에 가린다
    base = "http://orders.internal/" + "p" * 172          # 195자 → 주소가 200자 경계에 걸친다
    rows = [[summary(1, Http={"HttpURL": base + shapes.private_ip(), "HttpMethod": "GET"})]]
    cut = json.loads(tf.find_traces(FakeXRay(rows), service_name="order-api", now=NOW, scrub=tool_policy.redact))
    assert cut["traces"][0]["http"]["url"] == base + "<ip>"
    raw = json.loads(tf.find_traces(FakeXRay(rows), service_name="order-api", now=NOW))
    assert raw["traces"][0]["http"]["url"] == (base + shapes.private_ip())[:200]  # scrub 없이는 원문을 자를 뿐이다
