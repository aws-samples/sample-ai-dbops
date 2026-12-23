"""노출 정책(fail-closed), 도구 설명, 결과 자르기, 실패 → 예외 변환(표식) 시험. 표준 라이브러리만 사용."""

import asyncio
import inspect
import re
import time

import pytest

import tool_policy as tp

WRITE_WORDS = re.compile(r"^(create|delete|batch_delete|update|put|set|start|stop|enable|disable|remove)_")
ALL_UPSTREAM = [*tp.EXPOSED_UPSTREAM_TOOLS, *tp.REMOVED_UPSTREAM_TOOLS]


class Boom(Exception):
    """시험용 error_cls (실제 서버에서는 MCP SDK 의 ToolError)."""


def run(coro):
    return asyncio.run(coro)


# ───────────────────────────── 노출 목록 ─────────────────────────────

def test_exposed_tools_are_exactly_the_curated_names():
    assert sorted(tp.EXPOSED_UPSTREAM_TOOLS) == [
        "audit_service_operations", "audit_services", "audit_slos", "get_endpoint_performance",
        "get_group_dependencies", "get_slo", "get_xray_trace", "list_change_events", "list_monitored_services",
        "list_slos", "query_service_metrics"]
    assert tp.expected_tool_names() == sorted([*tp.EXPOSED_UPSTREAM_TOOLS, "find_traces"])
    assert len(tp.expected_tool_names()) == 12


def test_classification_covers_38_upstream_tools_without_overlap():
    assert len(ALL_UPSTREAM) == len(set(ALL_UPSTREAM)) == 38


def test_no_write_tool_is_exposed():
    for name in tp.expected_tool_names():
        assert not WRITE_WORDS.match(name), name
    for name in ("create_instrumentation", "delete_instrumentation", "batch_delete_instrumentations_by_scope",
                 "batch_delete_instrumentations_by_arns"):
        assert name in tp.REMOVED_UPSTREAM_TOOLS and name not in tp.EXPOSED_UPSTREAM_TOOLS


def test_tools_that_cannot_work_here_are_removed():
    assert "search_transaction_spans" in tp.REMOVED_UPSTREAM_TOOLS  # Transaction Search 꺼짐
    assert all(reason.strip() for reason in tp.REMOVED_UPSTREAM_TOOLS.values())


def test_exposed_tools_only_need_read_actions():
    actions = {a for acts in tp.EXPOSED_UPSTREAM_TOOLS.values() for a in acts} | set(tp.HELPER_TOOL_ACTIONS)
    assert actions and all(re.fullmatch(r"[a-z-]+:(Get|List|BatchGet)[A-Za-z]+", a) for a in actions), actions


def test_plan_removals_accepts_only_the_pinned_inventory():
    assert tp.plan_removals(ALL_UPSTREAM) == sorted(tp.REMOVED_UPSTREAM_TOOLS)


def test_plan_removals_fails_closed_on_a_new_upstream_tool():
    with pytest.raises(tp.ToolInventoryError, match="drop_everything"):
        tp.plan_removals([*ALL_UPSTREAM, "drop_everything"])


def test_plan_removals_fails_on_a_missing_tool_duplicates_and_helper_collision():
    with pytest.raises(tp.ToolInventoryError, match="get_xray_trace"):
        tp.plan_removals([n for n in ALL_UPSTREAM if n != "get_xray_trace"])
    with pytest.raises(tp.ToolInventoryError, match="duplicate"):
        tp.plan_removals([*ALL_UPSTREAM, ALL_UPSTREAM[0]])
    with pytest.raises(tp.ToolInventoryError, match="find_traces"):
        tp.plan_removals([*ALL_UPSTREAM, tp.HELPER_TOOL])


# ───────────────────────────── 도구 설명 ─────────────────────────────

def test_every_exposed_tool_has_its_own_short_description():
    assert set(tp.DESCRIPTIONS) == set(tp.expected_tool_names())
    for name, text in tp.DESCRIPTIONS.items():
        assert 200 <= len(text) <= tp.MAX_DESCRIPTION_CHARS == 800, (name, len(text))
        assert text.isascii() and text == text.strip() and "\n" not in text, name
        assert '"' not in text, name  # 큰따옴표는 tools/list 에서 이스케이프되어 정의를 키운다
        assert "Returns" in text and "Argument" in text or name == "list_monitored_services", name


def test_descriptions_never_name_a_tool_that_is_not_exposed():
    exposed = set(tp.expected_tool_names())
    for name, text in tp.DESCRIPTIONS.items():
        for removed in [*tp.REMOVED_UPSTREAM_TOOLS, "audit_service_health"]:  # 뒤의 것은 상위 설명에 남은 옛 이름
            assert not re.search(rf"(?<![A-Za-z0-9_]){re.escape(removed)}(?![A-Za-z0-9_])", text), (name, removed)
        # 설명이 가리키는 다른 도구는 모두 실제로 노출된 이름이다
        for mentioned in re.findall(r"\b(?:list|get|audit|find|query|search|create|delete)_[a-z_]+\b", text):
            assert mentioned in exposed, (name, mentioned)


def test_descriptions_state_the_rules_this_deployment_enforces():
    for name in ("audit_services", "audit_service_operations", "audit_slos"):
        text = tp.DESCRIPTIONS[name]
        assert "start_time and end_time (both required" in text and "wildcards are refused" in text, name
    for name in ("find_traces", "list_change_events", "audit_services", "get_group_dependencies"):
        assert "ISO-8601" in tp.DESCRIPTIONS[name] and "unix seconds" in tp.DESCRIPTIONS[name], name
    assert "service_key_attributes (required" in tp.DESCRIPTIONS["list_change_events"]
    assert "key_attributes (required" in tp.DESCRIPTIONS["list_slos"]
    assert "service_name (required" in tp.DESCRIPTIONS["get_endpoint_performance"]
    assert "hours (1-24" in tp.DESCRIPTIONS["query_service_metrics"]
    assert "not_in_allowed_environment" in tp.DESCRIPTIONS["get_xray_trace"]
    assert "root_cause_summary" in tp.DESCRIPTIONS["find_traces"] and "get_xray_trace" in tp.DESCRIPTIONS["find_traces"]
    assert "allowed environment" in tp.DESCRIPTIONS["list_monitored_services"]


def test_role_actions_are_the_union_of_the_policy_tables():
    actions = tp.role_actions()
    assert set(tp.AUDIT_SUPPORTING_ACTIONS) == {"application-signals:BatchGetServiceLevelObjectiveBudgetReport",
                                                "cloudwatch:GetMetricData", "cloudwatch:ListMetrics"}
    assert set(tp.AUDIT_SUPPORTING_ACTIONS) <= actions and set(tp.HELPER_TOOL_ACTIONS) <= actions
    assert len(actions) == 20
    writes = sorted(a for a in actions if not re.fullmatch(r"[a-z-]+:(Get|List|BatchGet)[A-Za-z]+", a))
    assert writes == sorted(tp.OWN_LOG_ACTIONS)  # 자기 로그 쓰기 말고는 읽기 액션뿐
    # 환경 결속이 쓰는 조회도 실행 역할 안에 있다
    assert {"application-signals:ListServices", "application-signals:ListServiceLevelObjectives",
            "xray:BatchGetTraces"} <= actions
    assert tp.WRAPPER_SERVED_TOOLS == ("list_monitored_services",)
    assert set(tp.WRAPPER_SERVED_TOOLS) <= set(tp.EXPOSED_UPSTREAM_TOOLS)


# ───────────────────────────── 자르기 ─────────────────────────────

def test_clip_keeps_short_text_untouched():
    assert tp.clip("x" * 12000) == "x" * 12000


def test_clip_marks_truncation_and_never_exceeds_the_limit():
    text = "".join(str(i % 10) for i in range(50000))
    out = tp.clip(text, 12000)
    assert len(out) == 12000
    assert "[TRUNCATED by appsignals-mcp: result was 50000 characters, limit is 12000." in out
    kept = out.split("\n\n[TRUNCATED")[0]
    assert text.startswith(kept) and len(kept) > 11000


def test_to_text_serialises_structures_compactly():
    assert tp.to_text("plain") == "plain"
    assert tp.to_text({"a": [1, "한"], "b": None}) == '{"a":[1,"한"],"b":null}'


# ───────────────────────────── 실패 판정 ─────────────────────────────

@pytest.mark.parametrize("text", [
    "Error: end_time must be greater than start_time.",
    "AWS Error: User is not authorized to perform: application-signals:ListServices",
    "Error getting SLI status: boom",
    "Error listing canaries: boom",
    "❌ Error in comprehensive failure analysis: boom",
    '[MCP-SERVICE] Audit\n\n{\n  "AuditFindings": [],\n  "ListAuditFindingsErrors": [{"error": "API call failed"}]\n}',
    # list_change_events 는 실패를 JSON 문자열로 돌려준다 (change_tools.py)
    '{"error": "start_time must be before end_time", "start_time": "2026-11-17T10:00:00+00:00"}',
    '{"error": "AWS API error: not authorized", "error_code": "AccessDeniedException", "service_key_attributes": null}',
    '{\n  "suggestion": "set comprehensive_history=False",\n  "error": "service_key_attributes is required"\n}',
])
def test_failure_reason_detects_upstream_error_text(text):
    assert tp.failure_reason(text) == text.strip()


@pytest.mark.parametrize("value", [
    "No services found in Application Signals.",
    "Service 'x' not found in Application Signals.",
    "Metrics for svc - Error\nTime Range: Last 1 hour(s)",
    "Errors by operation:\n- GET /",
    '{\n  "AuditFindings": []\n}',
    '{"AuditFindings": [{"x": 1}], "ListAuditFindingsErrors": [{"error": "partial"}]}',
    '{"change_events": [], "total_events": 0, "events_by_type": {}}',
    '{"change_events": [{"event_name": "UpdateFunctionCode"}], "error": "partial"}',
    '{"service_name": "x", "matched_counts": {"fault": 0, "error": 3}, "traces": []}',  # find_traces
    '{"error": "cut off',  # JSON 이 아니면 판정하지 않는다
    '["error"]',
    {"traces": [{"trace_id": "1-a"}], "unprocessed_trace_ids": []},
    {"traces": [{"segments": [{"error": True}]}], "error": None},
    ["Error: inside a list is not an upstream failure string"],
])
def test_failure_reason_leaves_normal_results_alone(value):
    assert tp.failure_reason(value) is None


def test_failure_reason_detects_error_dict():
    assert tp.failure_reason({"error": "Too many trace IDs (6)."}) == "Too many trace IDs (6)."


# ───────────────────────────── guard ─────────────────────────────

async def upstream_like(service_name: str, hours: int = 1) -> str:
    """Upstream docstring."""
    return f"{service_name}:{hours}"


def test_guard_keeps_name_doc_and_signature_of_the_wrapped_tool():
    g = tp.guard("upstream_like", upstream_like, error_cls=Boom)
    assert g.__name__ == "upstream_like" and g.__doc__ == "Upstream docstring."
    assert inspect.signature(g) == inspect.signature(upstream_like)
    assert inspect.iscoroutinefunction(g)
    assert run(g(service_name="svc", hours=3)) == "svc:3"


def test_guard_runs_sync_and_async_tools_and_returns_text():
    assert run(tp.guard("d", lambda: {"traces": [1]}, error_cls=Boom)()) == '{"traces":[1]}'

    async def coro():
        return "ok"
    assert run(tp.guard("c", coro, error_cls=Boom)()) == "ok"


def test_guard_clips_long_results():
    out = run(tp.guard("big", lambda: "y" * 30000, error_cls=Boom, max_chars=2000)())
    assert len(out) == 2000 and "[TRUNCATED by appsignals-mcp" in out


def test_guard_turns_error_text_into_an_exception():
    with pytest.raises(Boom, match="^APPSIGNALS_TOOL_ERROR: Error: `service_targets` must be valid JSON"):
        run(tp.guard("a", lambda: "Error: `service_targets` must be valid JSON (array).", error_cls=Boom)())
    with pytest.raises(Boom, match="^APPSIGNALS_TOOL_ERROR: No trace IDs provided"):
        run(tp.guard("x", lambda: {"error": "No trace IDs provided."}, error_cls=Boom)())


def test_every_failure_raised_by_guard_starts_with_the_marker():
    """실패 문구는 종류와 무관하게 고정 표식으로 시작한다 (워크플로가 실패 호출을 가려내는 기준)."""
    assert tp.MARKER == "APPSIGNALS_TOOL_ERROR" and tp.FAILURE_PREFIX == "APPSIGNALS_TOOL_ERROR: "

    def explode():
        raise RuntimeError("boom")

    class Bad(ValueError):
        tool_message = "Invalid argument: nope"

    def refuse():
        raise Bad("internal")

    cases = [
        (tp.guard("error_text", lambda: "AWS Error: denied", error_cls=Boom), {}),
        (tp.guard("error_dict", lambda: {"error": "Too many trace IDs (6)."}, error_cls=Boom), {}),
        (tp.guard("error_json", lambda: '{"error": "start_time must be before end_time"}', error_cls=Boom), {}),
        (tp.guard("exception", explode, error_cls=Boom), {}),
        (tp.guard("refused", refuse, error_cls=Boom), {}),
        (tp.guard("missing", lambda service_name=None: "ok", error_cls=Boom, required=("service_name",)), {}),
        (tp.guard("timeout", lambda: time.sleep(0.5) or "late", error_cls=Boom, timeout_seconds=0.05), {}),
        (tp.guard("audit_services", lambda **kw: "ok", error_cls=Boom, required=("start_time", "end_time")),
         {"service_targets": "[]"}),
        (tp.guard("list_change_events", lambda **kw: "ok", error_cls=Boom),
         {"start_time": "soon", "end_time": "later"}),
    ]
    for guarded, kwargs in cases:
        with pytest.raises(Boom) as info:
            run(guarded(**kwargs))
        assert str(info.value).startswith("APPSIGNALS_TOOL_ERROR: "), str(info.value)
        assert str(info.value).count(tp.MARKER) == 1
    # 성공 결과에는 표식이 없다
    assert tp.MARKER not in run(tp.guard("fine", lambda: "ok", error_cls=Boom)())
    # 긴 실패 문구도 표식을 포함해 상한 안에 든다
    with pytest.raises(Boom) as info:
        run(tp.guard("long", lambda: "Error: " + "x" * 5000, error_cls=Boom, max_chars=2000)())
    assert len(str(info.value)) == 2000 and str(info.value).startswith(tp.FAILURE_PREFIX)
    assert "[TRUNCATED by appsignals-mcp" in str(info.value)


def test_mark_failure_adds_the_marker_once():
    assert tp.mark_failure("Unknown tool: create_instrumentation") == \
        "APPSIGNALS_TOOL_ERROR: Unknown tool: create_instrumentation"
    already = "Error executing tool find_traces: APPSIGNALS_TOOL_ERROR: Invalid argument: x"
    assert tp.mark_failure(already) == already
    assert tp.failure_text("boom") == "APPSIGNALS_TOOL_ERROR: boom"


def test_guard_turns_exceptions_into_error_cls_with_type_and_message():
    def explode():
        raise RuntimeError("AccessDeniedException: not authorized")
    with pytest.raises(Boom, match="^APPSIGNALS_TOOL_ERROR: RuntimeError: AccessDeniedException: not auth") as info:
        run(tp.guard("e", explode, error_cls=Boom)())
    assert isinstance(info.value.__cause__, RuntimeError)


def test_guard_uses_tool_message_when_the_exception_provides_one():
    class Bad(ValueError):
        tool_message = "Invalid argument: service_name is required"

    def explode():
        raise Bad("internal")
    with pytest.raises(Boom, match="^APPSIGNALS_TOOL_ERROR: Invalid argument: service_name is required$"):
        run(tp.guard("e", explode, error_cls=Boom)())


def test_guard_rejects_missing_required_arguments_without_calling_the_tool():
    calls = []

    def tool(service_name=None, hours=24):
        calls.append(service_name)
        return "ok"
    g = tp.guard("get_endpoint_performance", tool, error_cls=Boom, required=("service_name",))
    for kwargs in ({}, {"service_name": None}, {"service_name": ""}):
        with pytest.raises(Boom, match="^APPSIGNALS_TOOL_ERROR: Invalid argument: service_name is required "
                                       "for get_endpoint_performance"):
            run(g(**kwargs))
    assert calls == []
    assert run(g(service_name="order-api")) == "ok" and calls == ["order-api"]
    assert tp.REQUIRED_ARGUMENTS["get_endpoint_performance"] == ("service_name",)  # 나머지는 test_scope.py
    assert set(tp.REQUIRED_ARGUMENTS) <= set(tp.EXPOSED_UPSTREAM_TOOLS)


def test_guard_times_out():
    async def scenario():
        started = time.monotonic()
        with pytest.raises(Boom, match="^APPSIGNALS_TOOL_ERROR: slow did not finish within 0.2 seconds"):
            await tp.guard("slow", lambda: time.sleep(0.8) or "late", error_cls=Boom, timeout_seconds=0.2)()
        return time.monotonic() - started
    assert run(scenario()) < 0.6  # 호출자는 도구 스레드가 끝나기를 기다리지 않는다


def test_guard_does_not_block_the_event_loop():
    """도구가 도는 동안에도 루프가 다른 일을 처리한다 (/ping 응답성)."""
    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02)
                ticks += 1
        task = asyncio.create_task(ticker())
        out = await tp.guard("slow", lambda: time.sleep(0.3) or "done", error_cls=Boom)()
        task.cancel()
        return out, ticks
    out, ticks = run(scenario())
    assert out == "done" and ticks >= 5
