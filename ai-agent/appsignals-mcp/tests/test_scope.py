"""환경 결속(tool_policy.Scope) 시험: 12개 도구가 허용 환경 밖의 환경·서비스·와일드카드를 거부하는지.

가짜 클라이언트(shapes.FakeSignals / FakeXRay)를 쓴다. 거부된 호출 뒤에는 상위 도구도, AWS 데이터 호출도
없어야 한다 — 시험마다 끝에서 확인한다. 표준 라이브러리만 사용.
"""

import asyncio
import json

import pytest

import shapes
import tool_policy as tp
import trace_finder as tf

ENV, OTHER = shapes.ENVIRONMENT, shapes.OTHER_ENVIRONMENT
WINDOW = {"start_time": "2026-11-17T11:30:00Z", "end_time": "2026-11-17T12:00:00Z"}
UPSTREAM_WINDOW = {"start_time": "2026-11-17 11:30:00", "end_time": "2026-11-17 12:00:00"}
# get_endpoint_performance: 제외할 오퍼레이션이 limit 자리를 차지하지 않도록 상위 도구에는 여유분을 더해 넘긴다
# (결과는 요청한 수로 다시 자른다 — test_operation_exclusion.py)
UPSTREAM_LIMIT = {"limit": tp.DEFAULT_ENDPOINT_LIMIT + tp.ENDPOINT_LIMIT_MARGIN}


class Boom(Exception):
    """시험용 error_cls (실제 서버에서는 MCP SDK 의 ToolError)."""


def make(rows=None, slos=None, traces=None, environments=(ENV,), responses=None):
    signals, xray = shapes.FakeSignals(rows, slos, responses), shapes.FakeXRay(traces)
    scope = tp.Scope(environments, signals=lambda: signals, xray=lambda: xray)
    return scope, signals, xray


def call(tool, kwargs, scope):
    """guard 를 거쳐 호출한다. 상위 함수 자리에는 받은 인자를 기록하는 함수를 둔다 → (결과 또는 예외, 기록)."""
    seen = []

    def upstream(**received):
        seen.append(received)
        return {"traces": [{"trace_id": i} for i in received["trace_ids"].split(",")],
                "unprocessed_trace_ids": []} if tool == "get_xray_trace" else "upstream-ok"

    guarded = tp.guard(tool, upstream, error_cls=Boom, required=tp.REQUIRED_ARGUMENTS.get(tool, ()), scope=scope)
    try:
        return asyncio.run(guarded(**kwargs)), seen
    except Boom as exc:
        return exc, seen


dumps = json.dumps


# ───────────────────────────── 거부: 다른 환경 / 다른 서비스 / 와일드카드 ─────────────────────────────
REFUSALS = shapes.OUT_OF_SCOPE_CALLS


@pytest.mark.parametrize("tool, kwargs, fragment", REFUSALS,
                         ids=[f"{tool}-{index}" for index, (tool, _, _) in enumerate(REFUSALS)])
def test_out_of_scope_call_is_refused_before_any_data_call(tool, kwargs, fragment):
    scope, signals, xray = make()
    outcome, seen = call(tool, kwargs, scope)
    assert isinstance(outcome, Boom), outcome
    assert str(outcome).startswith(tp.FAILURE_PREFIX) and fragment in str(outcome), str(outcome)
    assert seen == []                    # 상위 도구를 부르지 않았다
    signals.assert_no_data_calls()       # 범위 조회 말고는 AWS 호출이 없다
    assert xray.summary_calls == []
    # get_xray_trace 는 판정하려고 직접 한 번 읽는다. 형식이 틀린 id 는 그 호출도 없다
    assert len(xray.batch_calls) <= (1 if tool == "get_xray_trace" else 0)


def test_every_exposed_tool_has_refusal_cases_and_a_rule():
    scope, _, _ = make()
    assert scope.tools == set(tp.expected_tool_names())
    # list_monitored_services 는 인자가 없다 — 아래 시험이 "허용 환경의 서비스만 나온다"를 본다
    assert {tool for tool, _, _ in REFUSALS} == set(tp.expected_tool_names()) - {"list_monitored_services"}
    with pytest.raises(tp.ToolInventoryError, match="no scope rule"):
        tp.guard("brand_new_tool", lambda: "x", error_cls=Boom, scope=scope)
    with pytest.raises(tp.ScopeError, match="no scope rule"):
        scope.prepare("brand_new_tool", {}, {})


def test_refusal_names_the_allowed_services_but_keeps_the_list_short():
    scope, _, _ = make()
    outcome, _ = call("query_service_metrics", {"service_name": "billing-api", "metric_name": "Latency"}, scope)
    assert str(outcome).endswith("Allowed services: inventory-service, order-api, payment-service")
    outcome, _ = call("get_slo", {"slo_id": "nope"}, scope)
    assert str(outcome).endswith("Allowed SLOs: order-api-availability, order-api-latency, "
                                 "payment-service-availability")
    many, _, _ = make(rows=[shapes.service_row(f"service-{n:03d}", ENV) for n in range(45)], slos={})
    outcome, _ = call("query_service_metrics", {"service_name": "billing-api", "metric_name": "Latency"}, many)
    assert str(outcome).endswith("service-018, service-019, ... (25 more)") and "service-020" not in str(outcome)
    outcome, _ = call("get_slo", {"slo_id": "nope"}, many)
    assert str(outcome).endswith("Allowed SLOs: none")
    nothing, _, _ = make(rows=[])
    outcome, _ = call("query_service_metrics", {"service_name": "order-api", "metric_name": "Latency"}, nothing)
    assert str(outcome).endswith("Allowed services: none reported in the last 24 hours")


def test_name_that_also_exists_outside_is_refused_by_the_name_only_tool():
    """상위 query_service_metrics 는 이름만으로 첫 서비스를 고른다 → 같은 이름이 밖에도 있으면 묶을 수 없다."""
    rows = shapes.services(shapes.service_row("order-api", OTHER))
    scope, signals, _ = make(rows=rows)
    outcome, seen = call("query_service_metrics", {"service_name": "order-api", "metric_name": "Latency"}, scope)
    assert isinstance(outcome, Boom) and "also exists outside the allowed environment" in str(outcome)
    assert seen == []
    signals.assert_no_data_calls()
    # 환경을 받는 도구는 허용 환경의 것으로 정해진다
    outcome, seen = call("get_endpoint_performance", {"service_name": "order-api"}, scope)
    assert outcome == "upstream-ok" and seen[0]["environment"] == ENV


# ───────────────────────────── 허용: 상위 도구가 받는 인자 ─────────────────────────────

def test_list_monitored_services_lists_only_the_allowed_environment():
    scope, signals, _ = make()
    out = scope.describe_services()
    assert out["allowed_environments"] == [ENV] and out["count"] == 3
    assert [s["name"] for s in out["services"]] == list(shapes.SERVICES)
    assert all(s["environment"] == ENV and s["key_attributes"] == shapes.key_attributes(s["name"])
               for s in out["services"])
    # 지표 참조가 없는 서비스는 false (payment-service 의 fixture 에는 MetricReferences 가 비어 있다)
    assert {s["name"]: s["reports_application_signals_metrics"] for s in out["services"]} == {
        "inventory-service": True, "order-api": True, "payment-service": False}
    text = json.dumps(out)
    for foreign in ("billing-api", "nightly-report", "cards.example.com", OTHER, "lambda:default"):
        assert foreign not in text
    assert signals.names() == ["list_services"]

    empty_scope, _, _ = make(rows=[shapes.service_row("billing-api", OTHER)])
    empty = empty_scope.describe_services()
    assert empty["count"] == 0 and empty["services"] == [] and "No service of the allowed" in empty["note"]


def test_find_traces_gets_the_allowed_environment_filled_in():
    scope, signals, xray = make()
    outcome, seen = call("find_traces", {"service_name": "order-api", "environment": ""}, scope)
    assert outcome == "upstream-ok" and seen == [{"service_name": "order-api", "environment": ENV}]
    outcome, seen = call("find_traces", {"service_name": "billing-api", "environment": ENV}, scope)
    assert seen[0]["environment"] == ENV  # 서비스 이름은 묻지 않는다. 필터식의 annotation 이 환경에 묶는다
    assert signals.calls == [] and xray.batch_calls == []  # 범위 판단에 AWS 호출이 필요 없다
    expression = tf.build_filter_expression("billing-api", seen[0]["environment"])
    assert expression.endswith(f'AND annotation[aws.local.environment] = "{ENV}"')


def test_metric_tools_receive_the_allowed_service():
    scope, _, _ = make()
    outcome, seen = call("query_service_metrics", {"service_name": " order-api ", "metric_name": "Fault",
                                                   "statistic": "Sum", "hours": 1}, scope)
    assert outcome == "upstream-ok"
    assert seen == [{"service_name": "order-api", "metric_name": "Fault", "statistic": "Sum", "hours": 1}]
    outcome, seen = call("get_endpoint_performance", {"service_name": "payment-service", "environment": None,
                                                      "hours": 24}, scope)
    assert seen == [{"service_name": "payment-service", "environment": ENV, "hours": 24, **UPSTREAM_LIMIT}]
    outcome, seen = call("get_endpoint_performance", {"service_name": "payment-service", "environment": ENV}, scope)
    assert seen == [{"service_name": "payment-service", "environment": ENV, **UPSTREAM_LIMIT}]


def test_list_change_events_receives_canonical_key_attributes_and_utc_times():
    scope, _, _ = make()
    outcome, seen = call("list_change_events", {"start_time": "2026-11-17T20:30:00+09:00", "end_time": "1794916800",
                                                "service_key_attributes": {"Name": "order-api"},
                                                "comprehensive_history": True}, scope)
    assert outcome == "upstream-ok"
    assert seen[0]["service_key_attributes"] == shapes.key_attributes("order-api")
    assert seen[0]["start_time"] == "2026-11-17 11:30:00"
    assert seen[0]["end_time"] == tf.parse_time("end_time", "1794916800").strftime("%Y-%m-%d %H:%M:%S")
    # 소문자 키도 받는다 (같은 서비스로 정규화)
    _, seen = call("list_change_events", {**WINDOW, "service_key_attributes": {
        "type": "Service", "name": "order-api", "environment": ENV}}, scope)
    assert seen[0]["service_key_attributes"] == shapes.key_attributes("order-api")


def test_audit_targets_are_rewritten_to_canonical_allowed_targets():
    scope, signals, _ = make()
    targets = [shapes.service_target("order-api"), {"Type": "service", "Service": "payment-service"},
               {"Type": "service", "Data": {"Service": "inventory-service"}},
               {"target_type": "service", "data": {"service": {"name": "order-api", "environment": ENV}}}]
    outcome, seen = call("audit_services", {**WINDOW, "service_targets": dumps(targets), "auditors": "all"}, scope)
    assert outcome == "upstream-ok"
    assert json.loads(seen[0]["service_targets"]) == [
        shapes.service_target(name) for name in ("order-api", "payment-service", "inventory-service", "order-api")]
    assert {k: seen[0][k] for k in UPSTREAM_WINDOW} == UPSTREAM_WINDOW and seen[0]["auditors"] == "all"

    operation = shapes.operation_target("order-api", "POST /orders", "Fault", environment=None)
    operation["Data"]["ServiceOperation"]["Unexpected"] = "dropped"
    outcome, seen = call("audit_service_operations", {**WINDOW, "operation_targets": dumps([operation])}, scope)
    assert json.loads(seen[0]["operation_targets"]) == [shapes.operation_target("order-api", "POST /orders", "Fault")]

    arn = shapes.arn_prefix() + ":slo/order-api-latency"
    outcome, seen = call("audit_slos", {**WINDOW, "slo_targets": dumps([
        shapes.slo_target("order-api-availability"), {"Type": "slo", "Data": {"Slo": {"SloArn": arn}}}])}, scope)
    assert json.loads(seen[0]["slo_targets"]) == [shapes.slo_target("order-api-availability"),
                                                  {"Type": "slo", "Data": {"Slo": {"SloArn": arn}}}]
    signals.assert_no_data_calls()  # 판정은 범위 조회만으로 한다


def test_audit_target_count_is_bounded():
    scope, _, _ = make()
    many = dumps([shapes.service_target()] * (tp.MAX_AUDIT_TARGETS + 1))
    outcome, seen = call("audit_services", {**WINDOW, "service_targets": many}, scope)
    assert isinstance(outcome, Boom) and "at most 10 targets" in str(outcome) and seen == []
    outcome, seen = call("audit_services", {**WINDOW, "service_targets": "not json"}, scope)
    assert isinstance(outcome, Boom) and "service_targets must be valid JSON" in str(outcome) and seen == []
    outcome, seen = call("audit_services", {**WINDOW, "service_targets": "[]"}, scope)
    assert isinstance(outcome, Boom) and "non-empty JSON array" in str(outcome) and seen == []


def test_slo_tools_accept_only_slos_of_allowed_services():
    scope, signals, _ = make()
    outcome, seen = call("get_slo", {"slo_id": "payment-service-availability"}, scope)
    assert outcome == "upstream-ok" and seen == [{"slo_id": "payment-service-availability"}]
    arn = shapes.arn_prefix() + ":slo/order-api-latency"
    outcome, seen = call("get_slo", {"slo_id": arn}, scope)
    assert seen == [{"slo_id": arn}]
    # SLO 목록은 허용 서비스에 대해서만 읽는다 (서비스 3개 → 3번)
    listed = [kwargs["KeyAttributes"]["Name"] for name, kwargs in signals.calls
              if name == "list_service_level_objectives"]
    assert listed == list(shapes.SERVICES)
    assert {slo["Name"] for slo in scope.slos()} == {"order-api-availability", "order-api-latency",
                                                     "payment-service-availability"}

    outcome, seen = call("list_slos", {"key_attributes": dumps({"Name": "order-api"}),
                                       "include_linked_accounts": True, "max_results": 50}, scope)
    assert json.loads(seen[0]["key_attributes"]) == shapes.key_attributes("order-api")
    assert seen[0]["include_linked_accounts"] is False and seen[0]["max_results"] == 50


def test_group_dependencies_accepts_exactly_an_allowed_environment():
    scope, _, _ = make()
    outcome, seen = call("get_group_dependencies", {"group_name": f" {ENV} ", "start_time": None,
                                                    "end_time": None}, scope)
    assert outcome == "upstream-ok" and seen == [{"group_name": ENV, "start_time": None, "end_time": None}]
    outcome, seen = call("get_group_dependencies", {"group_name": ENV, **WINDOW}, scope)
    assert {k: seen[0][k] for k in UPSTREAM_WINDOW} == UPSTREAM_WINDOW
    outcome, seen = call("get_group_dependencies", {"group_name": ENV, "start_time": "last week"}, scope)
    assert isinstance(outcome, Boom) and "start_time must be ISO-8601" in str(outcome) and seen == []


def test_group_dependencies_without_services_does_not_list_the_accounts_other_groups():
    """상위 도구는 그룹에 서비스가 없으면 계정 전체의 그룹(다른 클러스터의 환경 값)을 나열한다 → 그 글을 바꾼다."""
    upstream_text = (f"⚠️ No services found in group '{ENV}'.\n\n📊 Scanned 87 total services.\n\n"
                     "📋 **Available ServiceGroups Found (GroupName=GroupValue):**\n"
                     f"   • Environment={OTHER}\n   • Environment=lambda:default\n   • Related=some-console\n")
    scope, _, _ = make()
    guarded = tp.guard("get_group_dependencies", lambda **kwargs: upstream_text, error_cls=Boom, scope=scope)
    text = asyncio.run(guarded(group_name=ENV))
    assert text.startswith("No services found in this group for the requested window.")
    assert text.endswith(f"Allowed environment(s): {ENV}")
    for leaked in (OTHER, "lambda:default", "some-console", "Scanned", "87"):
        assert leaked not in text
    # 서비스가 있는 정상 결과는 그대로 둔다
    normal = "🔗 **GROUP DEPENDENCIES: x**\n   order-api → payment-service\n"
    guarded = tp.guard("get_group_dependencies", lambda **kwargs: normal, error_cls=Boom, scope=scope)
    assert asyncio.run(guarded(group_name=ENV)) == normal


# ───────────────────────────── get_xray_trace ─────────────────────────────

def test_xray_trace_passes_only_allowed_traces_and_lists_the_rest():
    scope, _, xray = make()
    ids = f"{shapes.TRACE_ALLOWED}, {shapes.TRACE_FOREIGN},{shapes.TRACE_MISSING},{shapes.TRACE_UNANNOTATED}"
    outcome, seen = call("get_xray_trace", {"trace_ids": ids}, scope)
    assert seen == [{"trace_ids": shapes.TRACE_ALLOWED}]  # 상위 도구에는 허용된 trace 만
    assert xray.batch_calls == [[shapes.TRACE_ALLOWED, shapes.TRACE_FOREIGN, shapes.TRACE_MISSING,
                                 shapes.TRACE_UNANNOTATED]]
    out = json.loads(outcome)
    assert list(out) == ["traces", "unprocessed_trace_ids", "note", "not_in_allowed_environment"]
    assert out["traces"] == [{"trace_id": shapes.TRACE_ALLOWED}]
    assert out["unprocessed_trace_ids"] == [shapes.TRACE_MISSING]
    assert out["not_in_allowed_environment"] == [shapes.TRACE_FOREIGN, shapes.TRACE_UNANNOTATED]
    assert out["note"].startswith("1 trace(s) not found in X-Ray")


def test_xray_trace_without_refusals_keeps_the_upstream_shape():
    scope, _, _ = make()
    outcome, seen = call("get_xray_trace", {"trace_ids": shapes.TRACE_ALLOWED}, scope)
    assert json.loads(outcome) == {"traces": [{"trace_id": shapes.TRACE_ALLOWED}], "unprocessed_trace_ids": []}


def test_xray_trace_that_is_not_stored_is_a_normal_result_without_an_upstream_call():
    """찾지 못한 id 는 상위 도구에 넘기지 않는다 (그 사이 저장된 trace 가 검사 없이 나가지 않게)."""
    scope, _, xray = make()
    outcome, seen = call("get_xray_trace", {"trace_ids": shapes.TRACE_MISSING}, scope)
    assert seen == [] and len(xray.batch_calls) == 1
    out = json.loads(outcome)
    assert out["traces"] == [] and out["unprocessed_trace_ids"] == [shapes.TRACE_MISSING]
    assert "not found in X-Ray" in out["note"] and "not_in_allowed_environment" not in out


def test_xray_trace_ids_are_validated_and_converted_without_aws():
    hex32 = "6af6f319" + "aaaabbbbccccdddd00000001"
    assert tp.Scope.trace_ids(f"0x{hex32.upper()}, {shapes.TRACE_ALLOWED},{hex32}") == [
        (f"0x{hex32.upper()}", shapes.TRACE_ALLOWED)]  # 같은 trace 는 한 번만
    for bad in ("1-xyz", "1-6af6f319-short", "'; drop", None, 5):
        with pytest.raises(tp.InvalidArgument):
            tp.Scope.trace_ids(bad)
    with pytest.raises(tp.InvalidArgument, match="at most 5"):
        tp.Scope.trace_ids(",".join(f"1-6af6f319-{n:024x}" for n in range(6)))

    scope, _, xray = make()
    outcome, seen = call("get_xray_trace", {"trace_ids": hex32}, scope)
    out = json.loads(outcome)
    assert seen == [{"trace_ids": shapes.TRACE_ALLOWED}]
    assert out["trace_id_conversions"] == {hex32: shapes.TRACE_ALLOWED}


def test_environment_annotation_is_found_in_subsegments_and_with_underscores():
    def trace(trace_id, document):
        return {"Id": trace_id, "Segments": [{"Id": "s", "Document": json.dumps(document)}]}

    nested = trace("1-6af6f319-" + "a" * 24, {"name": "gateway", "subsegments": [
        {"name": "inner", "subsegments": [{"name": "order-api", "annotations": {"aws_local_environment": ENV}}]}]})
    broken = {"Id": "1-6af6f319-" + "b" * 24, "Segments": [{"Id": "s", "Document": "{not json"}]}
    wrong = trace("1-6af6f319-" + "c" * 24, {"name": "x", "annotations": {"aws.local.environment": ENV + "-2"}})
    scope, _, _ = make(traces=[nested, broken, wrong])
    allowed, refused, missing, excluded = scope.classify_traces([nested["Id"], broken["Id"], wrong["Id"]])
    assert allowed == [nested["Id"]] and refused == [broken["Id"], wrong["Id"]] and missing == [] and excluded == []


# ───────────────────────────── 환경 목록, 캐시, 조회 실패 ─────────────────────────────

def test_allowed_environments_are_required_and_validated():
    assert tp.Scope.parse_environments(f" {ENV} , eks:shop-cluster/batch,{ENV}") == (ENV, "eks:shop-cluster/batch")
    for empty in (None, "", " , "):
        with pytest.raises(tp.ScopeConfigError, match="is not set"):
            tp.Scope.parse_environments(empty)
    for bad in ("*", "eks:*/shop", 'eks:c/ns" OR service("x")', "eks:c/ns\nx"):
        with pytest.raises(tp.ScopeConfigError, match="invalid environment value"):
            tp.Scope.parse_environments(bad)
    with pytest.raises(tp.ScopeConfigError):
        tp.Scope([], signals=lambda: None, xray=lambda: None)


def test_with_several_allowed_environments_the_caller_must_choose():
    batch = "eks:shop-cluster/batch"
    rows = shapes.services(shapes.service_row("order-api", batch), shapes.service_row("report-job", batch))
    scope, signals, _ = make(rows=rows, environments=(ENV, batch))
    outcome, seen = call("find_traces", {"service_name": "order-api"}, scope)
    assert isinstance(outcome, Boom) and "environment is required; allowed:" in str(outcome) and seen == []
    outcome, seen = call("find_traces", {"service_name": "order-api", "environment": batch}, scope)
    assert seen[0]["environment"] == batch
    outcome, seen = call("get_endpoint_performance", {"service_name": "order-api"}, scope)
    assert isinstance(outcome, Boom) and "exists in several allowed environments" in str(outcome) and seen == []
    outcome, seen = call("get_endpoint_performance", {"service_name": "order-api", "environment": batch}, scope)
    assert seen == [{"service_name": "order-api", "environment": batch, **UPSTREAM_LIMIT}]
    outcome, seen = call("get_endpoint_performance", {"service_name": "report-job"}, scope)
    assert seen == [{"service_name": "report-job", "environment": batch, **UPSTREAM_LIMIT}]
    # 환경 인자가 없는 도구: 어느 쪽이 골라져도 허용 범위 안이라 받아들인다
    outcome, seen = call("query_service_metrics", {"service_name": "order-api", "metric_name": "Latency"}, scope)
    assert outcome == "upstream-ok" and seen == [{"service_name": "order-api", "metric_name": "Latency"}]
    outcome, seen = call("get_group_dependencies", {"group_name": batch}, scope)
    assert outcome == "upstream-ok"
    assert scope.describe_services()["count"] == 5
    signals.assert_no_data_calls()


def test_service_and_slo_lists_are_cached_for_60_seconds_and_paged():
    now = [1000.0]
    signals = shapes.FakeSignals(pages=3)
    scope = tp.Scope((ENV,), signals=lambda: signals, xray=lambda: None, clock=lambda: now[0])
    assert [s["Name"] for s in scope.services()] == list(shapes.SERVICES)
    assert signals.names() == ["list_services"] * 3  # NextToken 을 끝까지 따라간다
    assert [call[1].get("NextToken") for call in signals.calls] == [None, "1", "2"]
    first = signals.calls[0][1]
    assert first["MaxResults"] == 100 and (first["EndTime"] - first["StartTime"]).total_seconds() == 24 * 3600
    scope.service("order-api"), scope.slos(), scope.slos()
    assert signals.names().count("list_services") == 3
    assert signals.names().count("list_service_level_objectives") == 3
    now[0] += 59.0
    scope.services(), scope.slos()
    assert len(signals.calls) == 6
    now[0] += 2.0
    scope.services(), scope.slos()
    assert signals.names().count("list_services") == 6
    assert signals.names().count("list_service_level_objectives") == 6


def test_scope_lookup_failure_fails_the_call_closed():
    class Denied:
        def list_services(self, **kwargs):
            raise RuntimeError("AccessDeniedException: not authorized to perform application-signals:ListServices")

    scope = tp.Scope((ENV,), signals=lambda: Denied(), xray=lambda: None)
    for tool, kwargs in (("query_service_metrics", {"service_name": "order-api", "metric_name": "Latency"}),
                         ("get_slo", {"slo_id": "order-api-availability"}),
                         ("list_monitored_services", {})):
        seen = []
        fn = (lambda **kw: seen.append(kw) or "ok") if tool != "list_monitored_services" else scope.describe_services
        guarded = tp.guard(tool, fn, error_cls=Boom, scope=scope)
        with pytest.raises(Boom, match="AccessDeniedException") as info:
            asyncio.run(guarded(**kwargs))
        assert str(info.value).startswith(tp.FAILURE_PREFIX) and seen == []

    class Endless:
        def list_services(self, **kwargs):
            return {"ServiceSummaries": [], "NextToken": "again"}

    scope = tp.Scope((ENV,), signals=lambda: Endless(), xray=lambda: None)
    with pytest.raises(tp.ScopeError, match="too long to establish the allowed scope"):
        scope.services()


# ───────────────────────────── 시간 인자 (감사 도구는 필수) ─────────────────────────────

@pytest.mark.parametrize("tool, argument", [("audit_services", "service_targets"),
                                            ("audit_service_operations", "operation_targets"),
                                            ("audit_slos", "slo_targets")])
def test_audits_require_a_parseable_time_window(tool, argument):
    target = {"service_targets": shapes.service_target(), "operation_targets": shapes.operation_target(),
              "slo_targets": shapes.slo_target()}[argument]
    scope, signals, _ = make()
    base = {argument: dumps([target])}
    for kwargs, fragment in (
            ({**base}, "start_time, end_time is required"),
            ({**base, "start_time": None, "end_time": "2026-11-17 12:00:00"}, "start_time is required"),
            ({**base, "start_time": "2026-11-17 11:00:00", "end_time": ""}, "end_time is required"),
            ({**base, "start_time": "an hour ago", "end_time": "now"}, "start_time must be ISO-8601"),
            ({**base, "start_time": "2026-11-17 12:00:00", "end_time": "2026-11-17 11:00:00"},
             "end_time must be greater than start_time"),
            ({**base, "start_time": "2026-11-17 12:00:00", "end_time": "2026-11-17 12:00:00"},
             "end_time must be greater than start_time")):
        outcome, seen = call(tool, kwargs, scope)
        assert isinstance(outcome, Boom) and fragment in str(outcome), str(outcome)
        assert str(outcome).startswith(tp.FAILURE_PREFIX) and seen == []
    assert signals.calls == []  # 시간 검사는 범위 조회보다 먼저다
    outcome, seen = call(tool, {**base, "start_time": "1794915000", "end_time": "2026-11-17T12:00:00Z"}, scope)
    assert outcome == "upstream-ok"
    assert seen[0]["start_time"] == tf.parse_time("s", "1794915000").strftime("%Y-%m-%d %H:%M:%S")
    assert seen[0]["end_time"] == "2026-11-17 12:00:00"


def test_time_arguments_and_required_arguments_cover_the_right_tools():
    assert set(tp.TIME_ARGUMENTS) == {"audit_services", "audit_service_operations", "audit_slos",
                                      "list_change_events", "get_group_dependencies"}
    assert tp.REQUIRED_ARGUMENTS == {"get_endpoint_performance": ("service_name",),
                                     "audit_services": ("start_time", "end_time"),
                                     "audit_service_operations": ("start_time", "end_time"),
                                     "audit_slos": ("start_time", "end_time")}
    assert set(tp.REQUIRED_ARGUMENTS) | set(tp.TIME_ARGUMENTS) <= set(tp.EXPOSED_UPSTREAM_TOOLS)
    untouched = {"service_name": "x", "start_time": "whatever"}
    assert tp.normalize_times("query_service_metrics", untouched) is untouched
