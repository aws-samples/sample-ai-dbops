"""
다중 가설 조사(가설 생성 → 병렬 검증 → 판정)의 결정론 부분 오프라인 시험.

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests
"""

import json
import os
import sys
from pathlib import Path

import pytest

FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)
os.environ.update({"AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL, "AWS_REGION": "us-east-1",
                   "ACCOUNT_ID": "123456789012"})
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_DEFAULT_PROFILE", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import finalize  # noqa: E402
import reasoning  # noqa: E402

INC = "INC-20261031T000000Z-0000abcd"
BASE = json.dumps({"incident_id": INC, "target": {"cluster_id": "pg", "engine": "postgresql"}, "symptom": "느림",
                   "health_check": {"counts": {"ABNORMAL": 1}, "results": [{"id": "HC-PG-CPU", "status": "ABNORMAL"},
                                                                         {"id": "HC-PG-X", "status": "OK"}]},
                   "case_catalog": []})


def _out(doc) -> dict:
    return {"Output": {"Message": {"Content": [{"Text": json.dumps(doc, ensure_ascii=False)}]}}}


@pytest.fixture(autouse=True)
def _no_aws(monkeypatch):
    monkeypatch.setattr(reasoning, "steering", lambda i: [{"at": "t", "text": "배치 쪽을 먼저 봐"}])
    monkeypatch.setattr(reasoning, "journal_put", lambda *a, **k: None)
    monkeypatch.setattr(reasoning, "s3_put_json", lambda *a, **k: "s3://b/k")
    monkeypatch.setattr(reasoning, "step_log", lambda *a, **k: None)
    monkeypatch.setattr(reasoning, "_progress_rows", lambda i: [])


def _hyps(n=3, refute=True):
    return [{"id": f"H{i}", "statement": f"가설 {i}", "causal_key": f"mechanism_{i}", "perspective": "baseline_anomaly",
             "distinct_reason": f"독립 기전 {i}", "trigger_evidence": ["HC-PG-CPU"],
             "refute_plan": ["get_pg_locks: 대기 없음"] if refute else []} for i in range(1, n + 1)]


def test_parse_hypotheses_builds_parallel_items_with_steering():
    r = reasoning.parse_hypotheses({"incident_id": INC, "harness_output": _out({"hypotheses": _hyps()}),
                                    "investigator_message": BASE, "context": {"recent_changes": []}})
    assert r["valid"] and [i["session_id"] for i in r["items"]] == [f"{INC}-verify-h{i}" for i in (1, 2, 3)]
    msg = json.loads(r["items"][0]["message"])
    assert msg["hypothesis"]["id"] == "H1" and len(msg["other_hypotheses"]) == 2
    assert msg["steering"][0]["text"] == "배치 쪽을 먼저 봐"
    assert all(x["status"] != "OK" for x in msg["health_check"]["results"])      # OK 항목은 빼서 입력을 줄임


@pytest.mark.parametrize("hyps, why", [
    (_hyps(1), "2~4개"),
    (_hyps(5), "2~4개"),
    (_hyps(6), "2~4개"),
    (_hyps(3, refute=False), "refute_plan"),
    ([{"id": "X1", "statement": "a", "refute_plan": ["x"]}, {"id": "H2", "statement": "b", "refute_plan": ["y"]}], "형식"),
])
def test_parse_hypotheses_contract(hyps, why):
    r = reasoning.parse_hypotheses({"incident_id": INC, "harness_output": _out({"hypotheses": hyps}),
                                    "investigator_message": BASE, "context": {}})
    assert not r["valid"] and any(why in e for e in r["errors"]) and "repair_message" in r


@pytest.mark.parametrize("count", [2, 4])
def test_hypothesis_count_boundaries_preserve_all_candidates(count):
    r = reasoning.parse_hypotheses({"incident_id": INC, "harness_output": _out({"hypotheses": _hyps(count)}),
                                    "investigator_message": BASE, "context": {}})
    assert r["valid"]
    assert len(r["items"]) == len(r["hypotheses"]) == count


def _judge(monkeypatch, verifications, used):
    monkeypatch.setattr(reasoning, "_progress_rows", lambda i: [
        {"sk": f"PROGRESS#{phase}-{tool}", "phase": phase, "tool": tool, "status": "done",
         "ended_at": "2026-11-09T03:00:00Z", "result_ref": f"s3://b/{phase}/{tool}"}
        for phase, tools in used.items() for tool in tools])
    results = [{"id": v["id"], "output": _out(v)} for v in verifications]
    r = reasoning.judge_input({"incident_id": INC, "results": results, "hypotheses": _hyps(len(verifications)),
                               "investigator_message": BASE, "context": {}})
    return json.loads(r["message"])


def test_supported_without_counter_check_is_downgraded(monkeypatch):
    vs = [{"id": "H1", "status": "supported", "evidence_for": [{"tool": "get_pg_stat_activity", "observation": "x"}],
           "evidence_against_checked": []},
          {"id": "H2", "status": "supported", "evidence_for": [{"tool": "get_pg_locks", "observation": "y"}],
           "evidence_against_checked": [{"check": "락 대기", "tool": "get_pg_locks", "result": "없음", "outcome": "holds"}]}]
    m = _judge(monkeypatch, vs, {"verify-h1": {"get_pg_stat_activity"}, "verify-h2": {"get_pg_locks"}})
    v = {x["id"]: x for x in m["verifications"]}
    assert v["H1"]["status"] == "inconclusive" and v["H2"]["status"] == "supported"
    assert any("H1: 반증 조회 없음" in c for c in m["workflow_checks"])


def test_counter_check_must_be_a_real_tool_call(monkeypatch):
    # 반증으로 적은 도구를 그 세션에서 실제로 부르지 않았으면 반증으로 인정하지 않는다
    vs = [{"id": "H1", "status": "supported", "evidence_for": [{"tool": "get_pg_locks", "observation": "x"}],
           "evidence_against_checked": [{"check": "c", "tool": "get_pg_autovacuum_status", "result": "r"}]}]
    m = _judge(monkeypatch, vs, {"verify-h1": {"get_pg_locks"}})
    assert m["verifications"][0]["status"] == "inconclusive"


def test_shared_success_can_be_reused_for_counter_check(monkeypatch):
    # 동일 대상/기간의 성공 조회를 불필요하게 반복하도록 강제하지 않는다.
    vs = [{"id": "H1", "status": "supported",
           "evidence_for": [{"tool": "get_pg_stat_activity", "observation": "공유 관측"}],
           "evidence_against_checked": [{"check": "c", "tool": "get_pg_stat_activity", "result": "r", "outcome": "holds"}]},
          {"id": "H2", "status": "supported",
           "evidence_for": [{"tool": "get_pg_stat_activity", "observation": "공유 관측"}],
           "evidence_against_checked": [{"check": "c", "tool": "get_pg_locks", "result": "r", "outcome": "holds"}]}]
    m = _judge(monkeypatch, vs, {"hypothesize": {"get_pg_stat_activity"}, "verify-h1": set(), "verify-h2": {"get_pg_locks"}})
    v = {x["id"]: x for x in m["verifications"]}
    assert v["H1"]["status"] == "supported"
    assert v["H2"]["status"] == "supported" and not v["H2"]["evidence_for"][0].get("unverified")


def _counter(outcome, tool="get_pg_locks"):
    c = {"check": "락 대기가 원인인가?", "if_wrong": "대기 세션이 보여야 함", "observed": "waiting_locks 0", "tool": tool}
    return {**c, "outcome": outcome} if outcome is not None else c


def _sup(hid, counters):
    return {"id": hid, "status": "supported", "evidence_for": [{"tool": "get_pg_locks", "observation": "x"}],
            "evidence_against_checked": counters}


def test_counter_outcome_rules(monkeypatch):
    vs = [_sup("H1", [_counter("holds")]),                      # 유지
          _sup("H2", [_counter("holds"), _counter("contradicts")]),  # 모순이 하나라도 있으면 내림
          _sup("H3", [_counter("unclear")]),                    # 판단 불가뿐이면 내림
          _sup("H4", [_counter(None)]),                         # 누락은 판단 불가
          _sup("H5", [_counter("weird")])]                      # 모르는 값은 unclear
    used = {f"verify-h{i}": {"get_pg_locks"} for i in range(1, 6)}
    m = _judge(monkeypatch, vs, used)
    v = {x["id"]: x for x in m["verifications"]}
    assert [v[f"H{i}"]["status"] for i in range(1, 6)] == ["supported", "inconclusive", "inconclusive", "inconclusive", "inconclusive"]
    assert v["H4"]["evidence_against_checked"][0]["outcome"] == "unclear"
    assert v["H5"]["evidence_against_checked"][0]["outcome"] == "unclear"
    assert any("H2: 반증 조회에 contradicts" in c for c in m["workflow_checks"])
    assert any("H3: 반증이 모두 unclear" in c for c in m["workflow_checks"])
    assert "모순 신호" in v["H2"]["reason"]


def _refuted(hid):
    return {"id": hid, "status": "refuted", "evidence_for": [],
            "evidence_against_checked": [{**_counter("contradicts"), "check": "vacuum 후 감소하는가?"}]}


def _cross(target):
    return {"check": f"{target}(고회전 워크로드)가 맞다면 수정 활동이 있어야 하는가?", "if_wrong": "n_mod 증가",
            "observed": "n_mod_since_analyze=0", "tool": "get_pg_locks", "outcome": "contradicts"}


def test_contradicts_aimed_at_refuted_alternative_is_not_counted(monkeypatch):
    # PG10 회귀: H2 를 겨냥한 체크를 H1 아래에 두고 'H2 와 모순'의 뜻으로 contradicts 를 붙여 H1 이 강등됐다
    vs = [_sup("H1", [_counter("holds"), _cross("H2")]), _refuted("H2")]
    m = _judge(monkeypatch, vs, {"verify-h1": {"get_pg_locks"}, "verify-h2": {"get_pg_locks"}})
    v = {x["id"]: x for x in m["verifications"]}
    assert v["H1"]["status"] == "supported"
    assert v["H1"]["evidence_against_checked"][1]["outcome"] == "unclear"
    assert "H2" in v["H1"]["evidence_against_checked"][1]["outcome_note"]
    assert any("H1: 반증된 H2 대상 조회의 contradicts → unclear" in c for c in m["workflow_checks"])


def test_contradicts_aimed_at_live_alternative_still_downgrades(monkeypatch):
    # 겨냥한 대안이 살아 있으면 진짜 모순일 수 있으므로 그대로 둔다
    vs = [_sup("H1", [_counter("holds"), _cross("H2")]), _sup("H2", [_counter("holds")])]
    m = _judge(monkeypatch, vs, {"verify-h1": {"get_pg_locks"}, "verify-h2": {"get_pg_locks"}})
    v = {x["id"]: x for x in m["verifications"]}
    assert v["H1"]["status"] == "inconclusive" and v["H2"]["status"] == "supported"


def test_neutralized_cross_check_alone_does_not_confirm(monkeypatch):
    # unclear 로 내릴 뿐 holds 로 바꾸지 않는다: 이 가설 자체의 holds 반증이 없으면 여전히 강등
    vs = [_sup("H1", [_cross("H2")]), _refuted("H2")]
    m = _judge(monkeypatch, vs, {"verify-h1": {"get_pg_locks"}, "verify-h2": {"get_pg_locks"}})
    v = {x["id"]: x for x in m["verifications"]}
    assert v["H1"]["status"] == "inconclusive"


class _BudgetTable:
    updates: list = []

    def update_item(self, **kw):
        _BudgetTable.updates.append(kw)


def _rv(monkeypatch, verifications, used, base=BASE, results=None):
    _BudgetTable.updates = []
    monkeypatch.setattr(reasoning, "table", lambda: _BudgetTable())
    monkeypatch.setattr(reasoning, "_progress_rows", lambda i: [
        {"sk": f"PROGRESS#{phase}-{tool}", "phase": phase, "tool": tool, "status": "done",
         "ended_at": "2026-11-09T03:00:00Z", "result_ref": f"s3://b/{phase}/{tool}"}
        for phase, tools in used.items() for tool in tools])
    results = results or [{"id": v["id"], "output": _out(v)} for v in verifications]
    return reasoning.reverify_check({"incident_id": INC, "results": results, "hypotheses": _hyps(len(verifications)),
                                     "investigator_message": base})


def _refuted_with_support(hid, n_support):
    return {"id": hid, "status": "refuted",
            "evidence_for": [{"tool": "get_pg_locks", "observation": f"지지 {i}"} for i in range(n_support)],
            "evidence_against_checked": [{**_counter("contradicts"), "check": f"{hid} 순간값 확인"}],
            "reason": f"{hid} 기각 이유"}


ALL_USED = {"verify-h1": {"get_pg_locks"}, "verify-h2": {"get_pg_locks"}}


def test_reverify_picks_most_supported_when_all_refuted(monkeypatch):
    r = _rv(monkeypatch, [_refuted_with_support("H1", 2), _refuted_with_support("H2", 1)], ALL_USED)
    assert r["reverify"] and r["id"] == "H1" and r["session_id"] == f"{INC}-verify-h1"
    msg = json.loads(r["message"])["reverify"]
    assert msg["abnormal_checks"][0]["id"] == "HC-PG-CPU"
    assert msg["other_rejections"][0]["id"] == "H2" and "H2 기각 이유" in msg["other_rejections"][0]["reason"]
    assert msg["your_contradicts"][0]["check"] == "H1 순간값 확인"
    # 같은 세션 도구 예산에 재검증 몫을 더한다 (hook 은 extra_budget 을 읽는다)
    upd = _BudgetTable.updates[-1]
    assert upd["Key"] == {"pk": INC, "sk": "TOOLCOUNT#verify-h1"}
    assert upd["ExpressionAttributeValues"] == {":b": reasoning.REVERIFY_BUDGET}


def test_reverify_skips_do_not_touch_budget(monkeypatch):
    _rv(monkeypatch, [_refuted_with_support("H1", 2), _sup("H2", [_counter("holds")])], ALL_USED)
    assert _BudgetTable.updates == []


def test_reverify_skipped_when_any_hypothesis_survives(monkeypatch):
    # 다른 시나리오(하나라도 supported/inconclusive)는 동작이 그대로여야 한다
    vs = [_refuted_with_support("H1", 2), _sup("H2", [_counter("holds")])]
    assert _rv(monkeypatch, vs, ALL_USED) == {"reverify": False}


def test_reverify_skipped_without_abnormal_or_support_or_twice(monkeypatch):
    vs = [_refuted_with_support("H1", 2), _refuted_with_support("H2", 1)]
    ok = json.loads(BASE)
    ok["health_check"]["results"] = [{"id": "HC-PG-CPU", "status": "OK"}]
    assert _rv(monkeypatch, vs, ALL_USED, base=json.dumps(ok)) == {"reverify": False}
    assert _rv(monkeypatch, [_refuted_with_support("H1", 0), _refuted_with_support("H2", 0)], ALL_USED) == {"reverify": False}
    once = [{"id": v["id"], "output": _out(v), "reverified": v["id"] == "H1"} for v in vs]
    assert _rv(monkeypatch, vs, ALL_USED, results=once) == {"reverify": False}


def test_reverify_merge_replaces_only_valid_output():
    results = [{"id": "H1", "output": _out({"id": "H1", "status": "refuted"})}, {"id": "H2", "output": "x"}]
    new = _out({"id": "H1", "status": "supported"})
    merged = reasoning.reverify_merge({"results": results, "id": "H1", "output": new})["results"]
    assert merged[0]["output"] == new and merged[0]["reverified"] and merged[1] == results[1]
    bad = reasoning.reverify_merge({"results": results, "id": "H1", "output": {"Error": "Timeout"}})["results"]
    assert bad[0]["output"] == results[0]["output"] and bad[0]["reverify_error"]


def test_reverified_result_still_goes_through_rules(monkeypatch):
    # 재검증이 supported 라도 holds 반증이 없으면 규칙대로 inconclusive
    vs = [_sup("H1", [_counter("contradicts")]), _refuted_with_support("H2", 1)]
    monkeypatch.setattr(reasoning, "_progress_rows", lambda i: [
        {"sk": f"PROGRESS#{p}-get_pg_locks", "phase": p, "tool": "get_pg_locks", "status": "done",
         "ended_at": "t", "result_ref": f"s3://b/{p}"} for p in ("verify-h1", "verify-h2")])
    results = [{"id": "H1", "output": _out(vs[0]), "reverified": True}, {"id": "H2", "output": _out(vs[1])}]
    m = json.loads(reasoning.judge_input({"incident_id": INC, "results": results, "hypotheses": _hyps(2),
                                          "investigator_message": BASE, "context": {}})["message"])
    v = {x["id"]: x for x in m["verifications"]}
    assert v["H1"]["status"] == "inconclusive" and v["H1"]["reverified"]
    assert any("H1: 모든 가설이 반증됐는데" in c for c in m["workflow_checks"])


def test_report_lines_show_structured_counter():
    lines = finalize._hyp_lines([{"id": "H1", "status": "supported", "statement": "s",
                                  "evidence_against_checked": [_counter("holds")]}])
    text = "\n".join(lines)
    assert "반증 확인 [가설 유지] 락 대기가 원인인가? (`get_pg_locks`)" in text
    assert "틀렸다면: 대기 세션이 보여야 함 / 실제: waiting_locks 0" in text


def test_failed_verification_becomes_inconclusive(monkeypatch):
    monkeypatch.setattr(reasoning, "_progress_rows", lambda i: [])
    r = reasoning.judge_input({"incident_id": INC, "results": [{"id": "H1", "error": "Timeout"}],
                               "hypotheses": _hyps(1), "investigator_message": BASE, "context": {}})
    v = json.loads(r["message"])["verifications"][0]
    assert v["status"] == "inconclusive" and "Timeout" in v["reason"]


class _Table:
    def __init__(self, item):
        self.item = item

    def get_item(self, Key):
        return {"Item": self.item} if self.item else {}


def test_enforce_final_rejects_root_cause_not_supported_in_verification(monkeypatch):
    monkeypatch.setattr(reasoning, "table", lambda: _Table({"verifications": [
        {"id": "H1", "status": "inconclusive"},
        {"id": "H2", "status": "supported", "evidence_for": [{"tool": "a"}, {"tool": "b"}]}]}))
    bad = {"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1"},
           "hypotheses": [{"id": "H1", "status": "supported"}, {"id": "H2", "status": "supported"}]}
    errs = reasoning.enforce_final(bad, INC)
    assert any("H1" in e for e in errs)
    ok = {"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H2"},
          "hypotheses": [{"id": "H1", "status": "inconclusive"}, {"id": "H2", "status": "supported", "evidence_for": [{"tool": "a"}, {"tool": "b"}]}]}
    assert reasoning.enforce_final(ok, INC) == []
    d = reasoning.downgrade(bad, errs)
    assert d["verdict"] == "data_insufficient" and d["root_cause"]["hypothesis_id"] is None


def test_root_cause_needs_two_distinct_tools(monkeypatch):
    monkeypatch.setattr(reasoning, "table", lambda: _Table({"verifications": [
        {"id": "H1", "status": "supported", "evidence_for": [{"tool": "a"}, {"tool": "a"}]}]}))
    doc = {"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1"}, "hypotheses": [{"id": "H1", "status": "supported"}]}
    assert any("2개 미만" in e for e in reasoning.enforce_final(doc, INC))


def test_legacy_single_investigator_not_checked(monkeypatch):
    monkeypatch.setattr(reasoning, "table", lambda: _Table(None))
    assert reasoning.enforce_final({"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1"}}, INC) == []


def test_tool_name_with_argument_suffix_is_known():
    assert reasoning._tool_known("diag___get_database_insight_metrics(throughput)", {"get_database_insight_metrics"})
    assert not reasoning._tool_known("get_wait_events", {"get_database_insight_metrics"})


def test_judge_gets_only_supported_and_inconclusive(monkeypatch):
    saved = {}
    monkeypatch.setattr(reasoning, "journal_put", lambda i, sk, item: saved.setdefault(sk, item))
    vs = [_sup("H1", [_counter("holds")]),
          {"id": "H2", "status": "refuted", "reason": "temp 상승은 일회성", "evidence_for": [],
           "evidence_against_checked": [_counter("contradicts")]},
          {"id": "H3", "status": "inconclusive", "evidence_for": [], "evidence_against_checked": []}]
    m = _judge(monkeypatch, vs, {f"verify-h{i}": {"get_pg_locks"} for i in (1, 2, 3)})
    assert [v["id"] for v in m["verifications"]] == ["H1", "H3"]
    assert [h["id"] for h in m["hypotheses"]] == ["H1", "H3"]
    assert m["rejected"] == [{"id": "H2", "statement": "가설 2"}]
    observation = m["verifications"][0]["evidence_for"][0]
    assert observation["observation_id"].startswith("H1-E1-")
    assert observation == saved["HYPV"]["verifications"][0]["evidence_for"][0]
    # 리포트용 요약은 HYPV 에 남는다
    r = saved["HYPV"]["rejected"][0]
    assert r["id"] == "H2" and r["reason"] == "temp 상승은 일회성" and r["evidence_against_checked"][0]["outcome"] == "contradicts"


def test_healthy_with_supported_cause_is_violation(monkeypatch):
    monkeypatch.setattr(reasoning, "table", lambda: _Table({"verifications": [
        {"id": "H1", "status": "supported", "classification": "cause"},
        {"id": "H2", "status": "refuted", "classification": "unrelated"}]}))
    doc = {"verdict": "healthy", "root_cause": {"hypothesis_id": None},
           "hypotheses": [{"id": "H1", "status": "supported", "role": "contributing"}]}
    errs = reasoning.enforce_final(doc, INC)
    assert errs and "H1" in errs[0] and "healthy" in errs[0]
    # 지지된 원인 가설이 없으면 healthy 허용
    monkeypatch.setattr(reasoning, "table", lambda: _Table({"verifications": [
        {"id": "H1", "status": "supported", "classification": "symptom"}]}))
    assert reasoning.enforce_final(doc, INC) == []


def test_merge_rejected_appends_once(monkeypatch):
    monkeypatch.setattr(reasoning, "table", lambda: _Table({"rejected": [
        {"id": "H2", "statement": "가설 2", "reason": "r", "evidence_against_checked": []}]}))
    doc = {"hypotheses": [{"id": "H1", "status": "supported"}]}
    reasoning.merge_rejected(doc, INC)
    reasoning.merge_rejected(doc, INC)
    assert [(h["id"], h.get("status"), h.get("role")) for h in doc["hypotheses"]] == [
        ("H1", "supported", None), ("H2", "refuted", "rejected")]


@pytest.mark.parametrize("preview,failed", [
    ('{"error": "AMP 조회 실패: x"}', True),
    ('{"status": "error", "error": "bad_data"}', True),
    ('{"error": "x", "error_code": "AMP_QUERY_FAILED"}', True),
    ('{"status": "error", "result": []}', True),
    ('{"error_code": "AMP_QUERY_FAILED"}', True),
    ('{"status": "success", "result": []}', False),
    ('{"rows": [{"note": "error in text"}], "status": "UNKNOWN"}', False),
    ('{"status": "success", "result": [{"metric": {"error": "1"}}]}', False),
    ("", False),
])
@pytest.mark.parametrize("tool", ["query_prometheus", "diag___query_prometheus", "diag___get_window_top_sql",
                                  "diag___get_prometheus_engine_metrics"])
def test_amp_error_root_is_not_a_successful_call(tool, preview, failed):
    row = {"status": "done", "tool": tool, "result_preview": preview}
    assert reasoning._amp_result_failed(row) is failed
    assert reasoning._successful(row) is (not failed)


def test_amp_error_root_check_ignores_other_tools():
    row = {"status": "done", "tool": "diag___get_pg_locks", "result_preview": '{"error": "x"}'}
    assert reasoning._amp_result_failed(row) is False and reasoning._successful(row) is True
