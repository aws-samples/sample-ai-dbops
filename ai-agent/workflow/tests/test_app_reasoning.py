"""
애플리케이션 조사의 근거 검증 오프라인 시험: Application Signals 도구(appsignals___*) 호출 기록과 근거의 결속.

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests

범위
  - 근거가 도구를 접두사 없이 적든(find_traces) 전체 이름으로 적든(appsignals___find_traces) 실제 호출 기록에 묶인다
  - root cause 는 서로 다른 도구 2개의 지지 근거 + holds 인 반증 조회가 있어야 통과한다 (도구 하나로는 거절)
  - 래퍼의 실패 표시(APPSIGNALS_TOOL_ERROR)가 있는 호출은 근거로 세지 않는다. 다른 도구의 행에는 영향이 없다
  - Health Check 항목(HC-APP-*)은 두 번째 도구가 될 수 없다
"""

import copy
import json
import sys
from pathlib import Path

import pytest

WF = Path(__file__).resolve().parents[1]
AGENT = WF.parent
FIXTURES = WF / "tests" / "fixtures_app"
sys.path[:0] = [str(WF / "src"), str(WF), str(FIXTURES)]

import app_testkit as kit  # noqa: E402

kit.set_test_env()

import reasoning  # noqa: E402

INC = kit.INCIDENT
TRACE = "appsignals___find_traces"
XRAY = "appsignals___get_xray_trace"
METRIC = "appsignals___query_service_metrics"
MARKER = "APPSIGNALS_TOOL_ERROR"
TRACE_OBS = "fault 트레이스 5건 중 5건이 payment-service POST /payments 에서 끝남"
METRIC_OBS = "payment-service Fault Sum 이 00:53 부터 분당 40 으로 상승"
HYPS = [{"id": "H1", "statement": "payment-service 의 DB 호출 타임아웃", "causal_key": "db_timeout:payment-service"},
        {"id": "H2", "statement": "order-api 자체 MySQL 저장 실패", "causal_key": "db_lock:order-api"}]
BASE = {"incident_id": INC, "target": kit.app_target("order-api"), "symptom": "주문 API 오류 증가",
        "incident_window": {"start": "2026-11-18T00:42:00Z", "end": "2026-11-18T01:00:00Z"},
        "health_check": {"counts": {"ABNORMAL": 2, "UNKNOWN": 0, "OK": 4},
                         "results": [{"id": "HC-APP-FAULT", "status": "ABNORMAL", "value": 40},
                                     {"id": "HC-APP-LATENCY-P99", "status": "ABNORMAL", "value": 5000},
                                     {"id": "HC-APP-ERROR", "status": "OK"}]},
        "case_catalog": [{"case_id": "AP-TS-001", "title": "하위 서비스의 DB 호출 실패"}]}


def row(key, tool, phase="verify-h1", **extra):
    return kit.progress_row(key, tool, phase, **extra)


def h1(evidence_for, against=None, status="supported") -> dict:
    return {"id": "H1", "status": status, "classification": "root_cause_candidate", "summary": "하위 서비스 DB 타임아웃",
            "evidence_for": evidence_for, "reason": "트레이스와 지표가 일치",
            "evidence_against_checked": against if against is not None else [
                {"tool": XRAY, "check": "order-api 자체 MySQL 호출이 느린가", "if_wrong": "MySQL 구간이 길거나 fault",
                 "observed": "MySQL 구간 12ms, fault 없음", "outcome": "holds"}]}


H2_REFUTED = {"id": "H2", "status": "refuted", "classification": "rejected", "summary": "MySQL 구간 정상",
              "evidence_for": [], "reason": "MySQL 구간이 짧고 fault 없음",
              "evidence_against_checked": [{"tool": XRAY, "check": "MySQL 구간이 fault 인가", "if_wrong": "정상 구간",
                                            "observed": "MySQL 구간 12ms, fault 없음", "outcome": "contradicts"}]}
ROWS_OK = [row("t1", TRACE), row("m1", METRIC), row("x1", XRAY), row("x2", XRAY, "verify-h2")]


@pytest.fixture()
def flow(monkeypatch):
    """judge_input → enforce_final 을 Journal 대역으로 돌린다."""
    journal = kit.FakeJournal()
    monkeypatch.setattr(reasoning, "steering", lambda incident_id: [])
    monkeypatch.setattr(reasoning, "journal_put", journal.put)
    monkeypatch.setattr(reasoning, "s3_put_json", lambda *a, **k: "s3://journal/x")
    monkeypatch.setattr(reasoning, "step_log", lambda *a, **k: None)
    monkeypatch.setattr(reasoning, "table", lambda: journal)

    def run(rows, verification, hyps=HYPS, second=H2_REFUTED):
        monkeypatch.setattr(reasoning, "_progress_rows", lambda incident_id: copy.deepcopy(rows))
        results = [{"id": "H1", "output": kit.harness_output(verification)}]
        if second is not None:
            results.append({"id": "H2", "output": kit.harness_output(second)})
        out = reasoning.judge_input({"incident_id": INC, "hypotheses": copy.deepcopy(hyps), "results": results,
                                     "investigator_message": json.dumps(BASE, ensure_ascii=False), "context": {}})
        hypv = journal.items[(INC, "HYPV")]
        return {v["id"]: v for v in hypv["verifications"]}, hypv["workflow_checks"], json.loads(out["message"])
    run.journal = journal
    return run


def final_doc(verified: dict, tools=None) -> dict:
    """판정 출력: 검증 결과의 근거(도구 이름 + 관찰)를 그대로 옮긴 root cause."""
    evidence = [{"tool": e["tool"], "observation": e["observation"]} for e in verified["evidence_for"]
                if tools is None or e["tool"] in tools]
    return {"incident_id": INC, "verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1", "confidence": "high"},
            "hypotheses": [{"id": "H1", "status": "supported", "role": "root_cause", "case_id": "AP-TS-001",
                            "statement": HYPS[0]["statement"], "evidence_for": evidence, "evidence_against_checked": []}]}


# ── 도구 이름 정리 ──
@pytest.mark.parametrize("form", ["appsignals___{n}", "{n}", "already_observed:appsignals___{n}", "already_observed: {n}",
                                  "appsignals___{n}(service_name=order-api)", "{n}(order-api)", "appsignals___{n}: 5건",
                                  "  appsignals___{n} 결과"])
def test_tool_name_strips_the_appsignals_prefix(form):
    for name in kit.APPSIGNALS_TOOLS:
        assert reasoning._tool_name(form.format(n=name)) == name


def test_tool_name_strips_one_gateway_prefix_only():
    assert reasoning._TOOL_PREFIXES == ("diag___", "appsignals___")
    assert reasoning._tool_name("appsignals___diag___get_pg_locks") == "diag___get_pg_locks"
    assert reasoning._tool_name("diag___appsignals___find_traces") == "appsignals___find_traces"
    assert reasoning._tool_name("appsignals__find_traces") == "appsignals__find_traces"        # 밑줄 2개는 접두사가 아니다


def test_diag_and_appsignals_tool_names_do_not_overlap():
    """접두사를 떼고 비교하므로 두 Gateway 대상의 도구 이름이 겹치면 다른 대상의 호출이 근거로 잘못 묶인다."""
    sys.path.insert(0, str(AGENT / "gateway" / "src"))
    import tool_registry  # noqa: PLC0415
    assert len(tool_registry.TOOLS) == 54 and len(set(kit.APPSIGNALS_TOOLS)) == 12
    assert not set(tool_registry.TOOLS) & set(kit.APPSIGNALS_TOOLS)


# ── 근거 결속: 인용 방식과 무관하게 실제 호출에 묶인다 ──
@pytest.mark.parametrize("trace_cite,metric_cite", [
    ("find_traces", "query_service_metrics"),                                # 접두사 없이
    (TRACE, METRIC),                                                         # 전체 이름
    ("appsignals___find_traces(order-api, has_fault=true)", "query_service_metrics: Fault Sum"),
])
def test_citations_bind_to_appsignals_calls_and_stay_supported(flow, trace_cite, metric_cite):
    verified, checks, message = flow(ROWS_OK, h1([{"tool": trace_cite, "observation": TRACE_OBS},
                                                 {"tool": metric_cite, "observation": METRIC_OBS}]))
    v = verified["H1"]
    assert v["status"] == "supported" and not checks
    assert [(e["tool"], e["tool_use_id"], e["source_status"]) for e in v["evidence_for"]] == [
        ("find_traces", "t1", "unique_call"), ("query_service_metrics", "m1", "unique_call")]
    assert not any(e.get("unverified") for e in v["evidence_for"])
    counter = v["evidence_against_checked"][0]
    assert (counter["tool"], counter["tool_use_id"], counter["outcome"]) == ("get_xray_trace", "x1", "holds")
    assert v["tools_used"] == ["find_traces", "get_xray_trace", "query_service_metrics"]
    assert verified["H2"]["status"] == "refuted"
    # 판정 입력: 지지된 가설만, 반증된 가설은 한 줄
    assert [x["id"] for x in message["verifications"]] == ["H1"] and message["rejected"][0]["id"] == "H2"
    assert message["target"]["tool_args"]["service_name"] == "order-api"
    assert reasoning.enforce_final(final_doc(v), INC) == []


def test_metric_tool_plus_trace_tool_plus_holds_passes_final_check(flow):
    evidence = [{"tool": TRACE, "observation": TRACE_OBS, "trace_ids": ["1-00000000-000000000000000000000001"],
                 "service": "payment-service", "operation": "POST /payments"},
                {"tool": METRIC, "observation": METRIC_OBS, "service": "payment-service"}]
    verified, _, _ = flow(ROWS_OK, h1(evidence))
    doc = final_doc(verified["H1"])
    assert reasoning.enforce_final(doc, INC) == []
    # 판정이 옮겨 적은 근거는 검증 단계 사본으로 바뀐다 → 선택 필드(trace_ids, service, operation)가 남는다
    final = doc["hypotheses"][0]
    assert final["evidence_for"][0]["trace_ids"] == ["1-00000000-000000000000000000000001"]
    assert (final["evidence_for"][0]["service"], final["evidence_for"][0]["operation"]) == ("payment-service", "POST /payments")
    assert final["evidence_against_checked"][0]["outcome"] == "holds"
    view = reasoning.result_view({**doc, "root_cause": {"hypothesis_id": "H1"}})
    assert view["findings"][0]["role"] == "root_cause" and len(view["observations"]) == 2
    assert view["observations"][0]["trace_ids"] == ["1-00000000-000000000000000000000001"]


def test_reused_hypothesize_observation_binds_with_its_id(flow):
    rows = [row("shared", TRACE, "hypothesize"), row("m1", METRIC), row("x1", XRAY), row("x2", XRAY, "verify-h2")]
    verified, checks, _ = flow(rows, h1([{"tool": "already_observed:appsignals___find_traces", "observation": TRACE_OBS,
                                          "tool_use_id": "shared"},
                                         {"tool": METRIC, "observation": METRIC_OBS}]))
    v = verified["H1"]
    assert v["status"] == "supported" and not checks
    assert (v["evidence_for"][0]["tool_use_id"], v["evidence_for"][0]["source_status"]) == ("shared", "explicit")
    assert reasoning.enforce_final(final_doc(v), INC) == []


# ── root cause 규칙 ──
def test_single_tool_root_cause_is_rejected(flow):
    verified, _, _ = flow([row("t1", TRACE), row("x1", XRAY), row("x2", XRAY, "verify-h2")],
                          h1([{"tool": TRACE, "observation": TRACE_OBS},
                              {"tool": TRACE, "observation": "root_cause_summary: payment-service 5건"}]))
    assert verified["H1"]["status"] == "supported"          # 검증 자체는 지지 (실제 호출 + holds)
    errors = reasoning.enforce_final(final_doc(verified["H1"]), INC)
    assert errors == ["root cause H1 는 서로 다른 도구의 지지 증거가 2개 미만"]


def test_health_check_items_cannot_be_the_second_tool(flow):
    verified, checks, _ = flow([row("t1", TRACE), row("x1", XRAY), row("x2", XRAY, "verify-h2")],
                               h1([{"tool": TRACE, "observation": TRACE_OBS},
                                   {"tool": "HC-APP-LATENCY-P99", "observation": "p99 5000ms"},
                                   {"tool": "health_check", "observation": "HC-APP-FAULT ABNORMAL"}]))
    v = verified["H1"]
    assert [bool(e.get("unverified")) for e in v["evidence_for"]] == [False, True, True]
    assert [e.get("source_status") for e in v["evidence_for"][1:]] == ["missing", "missing"]
    assert len(checks) == 2
    assert reasoning.enforce_final(final_doc(v), INC) == ["root cause H1 는 서로 다른 도구의 지지 증거가 2개 미만"]


def test_two_tools_without_a_holding_counter_check_are_not_enough(flow):
    evidence = [{"tool": TRACE, "observation": TRACE_OBS}, {"tool": METRIC, "observation": METRIC_OBS}]
    no_counter, checks, _ = flow(ROWS_OK, h1(evidence, against=[]))
    assert no_counter["H1"]["status"] == "inconclusive" and "H1: 반증 조회 없음 → inconclusive" in checks
    unclear, checks, _ = flow(ROWS_OK, h1(evidence, against=[{"tool": XRAY, "check": "c", "observed": "판단 불가",
                                                             "outcome": "unclear"}]))
    assert unclear["H1"]["status"] == "inconclusive" and "H1: 반증이 모두 unclear → inconclusive" in checks
    # 호출 기록이 없는 도구로 한 반증 조회는 세지 않는다
    not_called, _, _ = flow([row("t1", TRACE), row("m1", METRIC), row("x2", XRAY, "verify-h2")], h1(evidence))
    assert not_called["H1"]["status"] == "inconclusive"
    errors = reasoning.enforce_final(final_doc({**not_called["H1"], "evidence_for": evidence}), INC)
    assert "H1: 검증 결과는 inconclusive 인데 supported 로 판정함" in errors


def test_judge_cannot_add_or_change_observations(flow):
    verified, _, _ = flow(ROWS_OK, h1([{"tool": TRACE, "observation": TRACE_OBS}, {"tool": METRIC, "observation": METRIC_OBS}]))
    doc = final_doc(verified["H1"])
    doc["hypotheses"][0]["evidence_for"][1]["observation"] = "payment-service Fault 가 10배 증가"
    assert "H1: 검증 결과에 없는 관찰을 판정에서 추가/변경함" in reasoning.enforce_final(doc, INC)


# ── 실패한 호출 ──
def test_marked_failure_does_not_count_as_evidence(flow):
    failed = row("m1", METRIC, result_preview='{"status": "success", "content": [{"text": "' + MARKER
                 + ': service is not in an allowed environment"}]}')
    assert failed["status"] == "done" and failed["result_has_error"] is False       # hook 표시만으로는 성공처럼 보이는 행
    assert reasoning._app_tool_failed(failed) and not reasoning._successful(failed)
    rows = [row("t1", TRACE), failed, row("x1", XRAY), row("x2", XRAY, "verify-h2")]
    assert reasoning._tools_by_phase(INC, rows) == {"verify-h1": {"find_traces", "get_xray_trace"},
                                                    "verify-h2": {"get_xray_trace"}}
    verified, checks, _ = flow(rows, h1([{"tool": TRACE, "observation": TRACE_OBS},
                                         {"tool": METRIC, "observation": METRIC_OBS}]))
    v = verified["H1"]
    assert v["evidence_for"][1]["unverified"] and v["evidence_for"][1]["source_status"] == "missing"
    assert v["tools_used"] == ["find_traces", "get_xray_trace"]
    assert any("query_service_metrics" in c for c in checks)
    assert reasoning.enforce_final(final_doc(v), INC) == ["root cause H1 는 서로 다른 도구의 지지 증거가 2개 미만"]


def test_all_calls_failed_makes_the_hypothesis_inconclusive(flow):
    bad = {"result_preview": f"{MARKER}: start_time is required"}
    rows = [row("t1", TRACE, **bad), row("m1", METRIC, **bad), row("x1", XRAY, **bad), row("x2", XRAY, "verify-h2")]
    verified, _, _ = flow(rows, h1([{"tool": TRACE, "observation": TRACE_OBS}, {"tool": METRIC, "observation": METRIC_OBS}]))
    assert verified["H1"]["status"] == "inconclusive"
    assert all(e["unverified"] for e in verified["H1"]["evidence_for"])


def test_a_later_successful_call_of_the_same_tool_still_counts(flow):
    rows = [row("m0", METRIC, result_preview=f"{MARKER}: hours must be >= 1"), row("m1", METRIC), row("t1", TRACE),
            row("x1", XRAY), row("x2", XRAY, "verify-h2")]
    verified, checks, _ = flow(rows, h1([{"tool": TRACE, "observation": TRACE_OBS}, {"tool": METRIC, "observation": METRIC_OBS}]))
    assert verified["H1"]["status"] == "supported" and not checks
    assert verified["H1"]["evidence_for"][1]["tool_use_id"] == "m1"         # 실패한 m0 가 아니라 성공한 m1 에 묶인다
    assert reasoning.enforce_final(final_doc(verified["H1"]), INC) == []


@pytest.mark.parametrize("extra", [{"status": "error"}, {"status": "running"}, {"status": "denied"},
                                  {"result_has_error": True}, {"error": "AccessDenied"}])
def test_hook_failure_flags_apply_to_appsignals_rows_too(extra):
    assert not reasoning._successful(row("t1", TRACE, **extra))
    assert reasoning._successful(row("t1", TRACE))


@pytest.mark.parametrize("tool", ["diag___get_pg_locks", "get_pg_locks", "diag___query_prometheus", "", None])
def test_marker_text_does_not_fail_rows_of_other_tools(tool):
    r = row("d1", tool, result_preview=f'{{"note": "{MARKER} 라는 문자열이 로그에 있음"}}')
    assert not reasoning._app_tool_failed(r) and reasoning._successful(r)


def test_marker_must_be_in_the_result_preview():
    assert not reasoning._app_tool_failed(row("t1", TRACE, input=f'{{"q": "{MARKER}"}}'))
    assert not reasoning._app_tool_failed({"tool": TRACE})                       # 미리보기가 없는 행
    assert reasoning._app_tool_failed({"tool": TRACE, "result_preview": f"Error executing tool: {MARKER}: x"})


# ── 가설 단계 공유 관측 · 검증 입력 ──
def test_shared_observations_skip_failures_and_keep_bare_names(monkeypatch):
    rows = [row("ok", TRACE, "hypothesize", result_preview="p" * 5000),
            row("bad", METRIC, "hypothesize", result_preview=f"{MARKER}: refused"),
            row("other", XRAY, "verify-h1")]
    monkeypatch.setattr(reasoning, "_progress_rows", lambda incident_id: rows)
    shared = reasoning._shared_observations(INC)
    assert [(s["tool"], s["tool_use_id"]) for s in shared] == [("find_traces", "ok")]
    assert len(shared[0]["result_preview"]) == reasoning.SHARED_PREVIEW == 1200
    assert "find_traces" in reasoning._available_evidence(BASE, {}, shared)


def test_parse_hypotheses_builds_verify_sessions_for_a_service_target(monkeypatch):
    monkeypatch.setattr(reasoning, "steering", lambda incident_id: [])
    monkeypatch.setattr(reasoning, "journal_put", lambda *a, **k: None)
    monkeypatch.setattr(reasoning, "s3_put_json", lambda *a, **k: "s3://journal/x")
    monkeypatch.setattr(reasoning, "step_log", lambda *a, **k: None)
    monkeypatch.setattr(reasoning, "_progress_rows", lambda incident_id: [row("ok", TRACE, "hypothesize")])
    hyps = [{**h, "perspective": "dependency", "refute_plan": ["get_xray_trace: 다른 구간 확인"],
             "support_plan": ["1-00000000-000000000000000000000001"]} for h in HYPS]
    out = reasoning.parse_hypotheses({"incident_id": INC, "attempt": 1, "harness_output": kit.harness_output({"hypotheses": hyps}),
                                      "investigator_message": json.dumps(BASE, ensure_ascii=False), "context": {}})
    assert out["valid"] and [i["session_id"] for i in out["items"]] == [f"{INC}-verify-h1", f"{INC}-verify-h2"]
    message = json.loads(out["items"][0]["message"])
    assert message["target"]["tool_args"]["service_key_attributes"] == {"Type": "Service", "Name": "order-api",
                                                                       "Environment": kit.ENVIRONMENT}
    assert message["already_observed"][0]["tool"] == "find_traces" and message["budget"] == {"max_tool_calls": 4}
    assert [r["id"] for r in message["health_check"]["results"]] == ["HC-APP-FAULT", "HC-APP-LATENCY-P99"]


def test_reverify_is_requested_when_every_hypothesis_is_refuted_despite_abnormal_checks(flow, monkeypatch):
    refuted = {**h1([{"tool": TRACE, "observation": TRACE_OBS}], status="refuted",
                    against=[{"tool": XRAY, "check": "payment 구간이 fault 인가", "if_wrong": "정상", "observed": "fault 없음",
                              "outcome": "contradicts"}])}
    monkeypatch.setattr(reasoning, "_progress_rows", lambda incident_id: copy.deepcopy(ROWS_OK))
    out = reasoning.reverify_check({"incident_id": INC, "hypotheses": copy.deepcopy(HYPS),
                                    "investigator_message": json.dumps(BASE, ensure_ascii=False),
                                    "results": [{"id": "H1", "output": kit.harness_output(refuted)},
                                                {"id": "H2", "output": kit.harness_output(H2_REFUTED)}]})
    assert out["reverify"] is True and out["id"] == "H1" and out["session_id"] == f"{INC}-verify-h1"
    assert [c["id"] for c in json.loads(out["message"])["reverify"]["abnormal_checks"]] == ["HC-APP-FAULT", "HC-APP-LATENCY-P99"]
    assert flow.journal.updates[0][:2] == (INC, "TOOLCOUNT#verify-h1")
