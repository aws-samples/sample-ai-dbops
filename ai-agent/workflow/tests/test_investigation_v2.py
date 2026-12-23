"""Synthetic regression cases. No AWS calls, live diagnosis, or injected incidents."""
import copy
import json
import os
import sys
from pathlib import Path

import pytest

FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)
os.environ.update(AWS_ACCESS_KEY_ID=FAKE_AWS_CREDENTIAL, AWS_SECRET_ACCESS_KEY=FAKE_AWS_CREDENTIAL, AWS_REGION="us-east-1", ACCOUNT_ID="123456789012")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import reasoning
import mitigation


def call(key="a", tool="get_pg_locks", phase="verify-h1", **kw):
    return {"sk": f"PROGRESS#{key}", "tool": tool, "phase": phase, "status": "done",
            "ended_at": "2026-11-09T03:00:00Z", "input": '{"db_identifier":"pg"}', "result_ref": f"s3://b/{key}", **kw}


def verification(tool="get_pg_locks", **ev):
    return {"id": "H1", "status": "supported", "classification": "root_cause_candidate",
            "evidence_for": [{"tool": tool, "observation": "blocking pid 123; waiters 2", **ev}],
            "evidence_against_checked": [{"tool": tool, "check": "다른 잠금인가", "observed": "동일 테이블 대기 2",
                                          "outcome": "holds", **ev}]}


@pytest.mark.parametrize("extra", [{"status": "error"}, {"status": "running"}, {"status": "denied"},
                                  {"result_has_error": True}, {"error": "AccessDenied"}])
def test_failed_calls_never_support_a_cause(extra):
    rows = [call(**extra)]
    used = reasoning._tools_by_phase("inc", rows)
    v, checks = verification(), []
    reasoning._bind_sources(v, rows, checks)
    reasoning._enforce_verification(v, used.get("verify-h1", set()), checks)
    assert v["status"] == "inconclusive"
    assert v["evidence_for"][0]["unverified"]


def test_pagination_keeps_later_successful_calls(monkeypatch):
    class Table:
        def query(self, **kwargs):
            if "ExclusiveStartKey" not in kwargs:
                return {"Items": [call("first", status="error")], "LastEvaluatedKey": {"pk": "inc", "sk": "cursor"}}
            assert kwargs["ExclusiveStartKey"]["sk"] == "cursor"
            return {"Items": [call("last", phase="hypothesize")]}
    monkeypatch.setattr(reasoning, "table", Table)
    assert len(reasoning._progress_rows("inc")) == 2
    shared = reasoning._shared_observations("inc")
    assert len(shared) == 1
    assert shared[0]["tool_use_id"] == "last"
    assert shared[0]["result_ref"] == "s3://b/last"
    assert shared[0]["collected_at"] and "observed_at" not in shared[0]


def test_shared_prefix_and_counter_reuse_preserve_source():
    rows = [call("shared", phase="hypothesize")]
    v, checks = verification("already_observed:diag___get_pg_locks"), []
    reasoning._bind_sources(v, rows, checks)
    reasoning._enforce_verification(v, set(), checks, {"get_pg_locks"})
    assert v["status"] == "supported"
    assert v["evidence_for"][0]["tool_use_id"] == "shared"
    assert not checks


@pytest.mark.parametrize("evidence", [{"tool_use_id": "missing"}, {"tool_use_id": "a", "result_ref": "s3://wrong"},
                                     {"tool_use_id": "foreign"}])
def test_wrong_explicit_sources_do_not_fall_back(evidence):
    rows = [call("a"), call("b"), call("foreign", phase="verify-h2")]
    v = verification(**evidence)
    reasoning._bind_sources(v, rows, [])
    assert v["evidence_for"][0]["unverified"]


def test_repeated_successful_calls_in_own_session_keep_evidence():
    """같은 세션에서 같은 도구를 여러 번 성공 호출해 ID 를 특정 못 해도 근거를 버리지 않는다 (MY07 #2, PG07 #2 회귀)."""
    rows = [call("a"), call("b")]
    used = reasoning._tools_by_phase("inc", rows)
    v, checks = verification(), []
    reasoning._bind_sources(v, rows, checks)
    reasoning._enforce_verification(v, used.get("verify-h1", set()), checks)
    ev = v["evidence_for"][0]
    assert not ev.get("unverified")
    assert ev["source_status"] == "same_tool_multiple_calls"
    assert set(ev["candidate_tool_use_ids"]) == {"a", "b"}
    assert v["status"] == "supported"


def test_ambiguity_across_sessions_is_still_unverified():
    rows = [call("a"), call("shared", phase="hypothesize")]
    v = verification()
    reasoning._bind_sources(v, rows, [])
    ev = v["evidence_for"][0]
    assert ev["tool_use_id"] == "a"  # 자기 세션 호출이 하나면 그것으로 특정
    rows = [call("x", phase="hypothesize"), call("y", phase="hypothesize")]
    v = verification()
    reasoning._bind_sources(v, rows, [])
    assert v["evidence_for"][0]["unverified"]


def test_exact_inputs_disambiguate_without_guessing():
    rows = [call("a"), call("b", input='{"db_identifier":"another"}')]
    v = verification(source_input={"db_identifier": "pg"})
    reasoning._bind_sources(v, rows, [])
    assert v["evidence_for"][0]["tool_use_id"] == "a"
    assert not v["evidence_for"][0].get("unverified")


def test_missing_outcome_and_missing_positive_evidence_are_not_support():
    v = verification()
    v["evidence_against_checked"][0].pop("outcome")
    reasoning._enforce_verification(v, {"get_pg_locks"}, [])
    assert v["status"] == "inconclusive"
    v = verification()
    v["evidence_for"] = []
    reasoning._enforce_verification(v, {"get_pg_locks"}, [])
    assert v["status"] == "inconclusive"


def test_a_rejected_explanation_also_needs_actual_evidence():
    v = verification()
    v["status"] = "refuted"
    reasoning._enforce_verification(v, {"get_pg_locks"}, [])
    assert v["status"] == "inconclusive"


def hypotheses():
    return [{"id": f"H{i}", "statement": f"메커니즘 {i}", "causal_key": f"mechanism_{i}", "refute_plan": ["조회"]}
            for i in (1, 2)]


def test_two_candidates_default_and_extra_candidates_require_collected_evidence():
    hs = hypotheses()
    assert reasoning._validate_hypotheses({"hypotheses": hs}) == []
    hs.append({**hs[0], "id": "H3", "statement": "독립 원인", "causal_key": "independent"})
    assert reasoning._validate_hypotheses({"hypotheses": hs})
    hs[-1].update(distinct_reason="최근 설정 변경", trigger_evidence=["context.recent_changes:0"])
    assert reasoning._validate_hypotheses({"hypotheses": hs}, {"context.recent_changes:0"}) == []
    assert reasoning._validate_hypotheses({"hypotheses": hs}, {"unrelated"})


def test_duplicate_mechanism_or_statement_is_rejected():
    hs = hypotheses()
    hs[1]["causal_key"] = hs[0]["causal_key"]
    assert any("causal_key" in e for e in reasoning._validate_hypotheses({"hypotheses": hs}))
    hs = hypotheses()
    hs[1]["statement"] = hs[0]["statement"]
    assert any("중복" in e for e in reasoning._validate_hypotheses({"hypotheses": hs}))


def test_judge_cannot_invent_observations_and_cannot_drop_provenance(monkeypatch):
    v = verification()
    v["evidence_for"].append({"tool": "get_pg_stat_activity", "observation": "idle in transaction pid 123"})
    reasoning._bind_sources(v, [call(), call("b", "get_pg_stat_activity")], [])
    class Table:
        def get_item(self, **kw):
            return {"Item": {"verifications": [v]}}
    monkeypatch.setattr(reasoning, "table", Table)
    doc = {"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1"}, "hypotheses": [
        {"id": "H1", "status": "supported", "evidence_for": [
            {"tool": e["tool"], "observation": e["observation"]} for e in v["evidence_for"]]}]}
    assert reasoning.enforce_final(doc, "inc") == []
    assert doc["hypotheses"][0]["evidence_for"][0]["result_ref"] == "s3://b/a"
    doc["hypotheses"][0]["evidence_for"][0]["observation"] = "invented"
    assert any("추가/변경" in e for e in reasoning.enforce_final(doc, "inc"))


def test_unresolved_explanations_prevent_healthy(monkeypatch):
    class Table:
        def get_item(self, **kw):
            return {"Item": {"verifications": [{"id": "H1", "status": "inconclusive"}]}}
    monkeypatch.setattr(reasoning, "table", Table)
    assert reasoning.enforce_final({"verdict": "healthy", "root_cause": {}, "hypotheses": []}, "inc")


def test_judge_selects_immutable_observations_by_id(monkeypatch):
    originals = [
        {"observation_id": "H1-E1-a", "tool": "get_mysql_innodb_status_summary",
         "observation": "ledger index deadlock; victim 42", "result_ref": "s3://b/monitor"},
        {"observation_id": "H1-E2-b", "tool": "get_mysql_top_queries",
         "observation": "ledger UPDATE errors increased 3 to 5", "result_ref": "s3://b/digest"},
    ]
    class Table:
        def get_item(self, **kw):
            return {"Item": {"verifications": [{"id": "H1", "status": "supported", "evidence_for": originals}]}}
    monkeypatch.setattr(reasoning, "table", Table)
    doc = {"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1"},
           "hypotheses": [{"id": "H1", "status": "supported", "evidence_for": [
               {"observation_id": "H1-E1-a", "observation": "model rewrote the values"},
               {"observation_id": "H1-E2-b"},
           ]}]}
    assert reasoning.enforce_final(doc, "inc") == []
    assert doc["hypotheses"][0]["evidence_for"] == originals


@pytest.mark.parametrize("bad_id", ["H2-E1-other", "invented", "", None])
def test_unknown_observation_id_cannot_fall_back_to_matching_text(monkeypatch, bad_id):
    original = {"observation_id": "H1-E1-a", "tool": "get_mysql_innodb_status_summary",
                "observation": "victim 42"}
    class Table:
        def get_item(self, **kw):
            return {"Item": {"verifications": [{"id": "H1", "status": "supported",
                                               "evidence_for": [original]}]}}
    monkeypatch.setattr(reasoning, "table", Table)
    doc = {"verdict": "data_insufficient", "root_cause": {},
           "hypotheses": [{"id": "H1", "status": "supported",
                           "evidence_for": [{**original, "observation_id": bad_id}]}]}
    assert any("추가/변경" in e for e in reasoning.enforce_final(doc, "inc"))
    assert doc["hypotheses"][0]["evidence_for"] == []


def test_two_observation_ids_from_one_tool_do_not_pass_root_gate(monkeypatch):
    originals = [
        {"observation_id": "H1-E1-a", "tool": "get_mysql_innodb_status_summary", "observation": "victim 42"},
        {"observation_id": "H1-E2-b", "tool": "get_mysql_innodb_status_summary", "observation": "deadlocks 117"},
    ]
    class Table:
        def get_item(self, **kw):
            return {"Item": {"verifications": [{"id": "H1", "status": "supported", "evidence_for": originals}]}}
    monkeypatch.setattr(reasoning, "table", Table)
    doc = {"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1"},
           "hypotheses": [{"id": "H1", "status": "supported", "evidence_for": [
               {"observation_id": o["observation_id"]} for o in originals]}]}
    assert any("2개 미만" in e for e in reasoning.enforce_final(doc, "inc"))


def test_missing_verification_results_are_not_silently_ignored(monkeypatch):
    monkeypatch.setattr(reasoning, "_progress_rows", lambda i: [])
    monkeypatch.setattr(reasoning, "steering", lambda i: [])
    monkeypatch.setattr(reasoning, "journal_put", lambda *a, **kw: None)
    monkeypatch.setattr(reasoning, "step_log", lambda *a, **kw: None)
    result = reasoning.judge_input({"incident_id": "inc", "hypotheses": hypotheses(), "results": [],
        "investigator_message": json.dumps({"target": {}, "health_check": {}})})
    vs = json.loads(result["message"])["verifications"]
    assert len(vs) == 2
    assert all(v["status"] == "inconclusive" for v in vs)


@pytest.mark.parametrize("scenario,statement", [
    ("PG01", "전수 조회가 CPU 부하에 기여"), ("MY07", "장기 트랜잭션이 행 잠금 대기를 발생시킴"),
    ("PG09", "테이블 자동 정리 비활성으로 dead tuple 적체")])
def test_public_result_model_is_case_independent_and_keeps_internal_audit(scenario, statement):
    evidence = {"tool": "tool", "observation": f"{scenario} synthetic observation", "tool_use_id": "a"}
    doc = {"root_cause": {"hypothesis_id": "H1"}, "hypotheses": [
        {"id": "H1", "statement": statement, "status": "supported", "evidence_for": [evidence, evidence]},
        {"id": "H2", "statement": "대안", "status": "refuted", "evidence_for": []}]}
    original = copy.deepcopy(doc)
    view = reasoning.result_view(doc)
    assert doc == original
    assert len(view["findings"]) == len(view["observations"]) == 1
    assert view["findings"][0]["observation_ids"] == [view["observations"][0]["id"]]
    assert view["findings"][0]["role"] == "root_cause"
    assert reasoning.result_view(doc) == view


def test_plan_requires_finding_observation_and_validation_link():
    view = {"findings": [{"id": "F-H1", "role": "root_cause", "observation_ids": ["O-a"]}],
            "observations": [{"id": "O-a"}]}
    step = {"finding_id": "F-H1", "observation_ids": ["O-a"], "rationale": "확인된 원인 제거",
            "expected_effect": "대기 감소", "pre_validate": ["블로커 재확인"], "post_validate": ["대기 0"],
            "rollback": "종료는 되돌릴 수 없음"}
    assert mitigation._plan_evidence_error(step, view) is None
    assert mitigation._plan_evidence_error({**step, "observation_ids": ["O-other"]}, view)
    assert mitigation._plan_evidence_error({**step, "finding_id": "unknown"}, view)
    assert mitigation._plan_evidence_error({**step, "post_validate": []}, view)
    view["observations"][0]["unverified"] = True
    assert mitigation._plan_evidence_error(step, view)


@pytest.mark.parametrize("executed,after,expected", [
    ([], [{"id": "a", "status": "OK"}, {"id": "b", "status": "OK"}], "INSUFFICIENT_DATA"),
    ([{"step_id": "S1", "status": "EXECUTED"}], [{"id": "a", "status": "OK"}], "INSUFFICIENT_DATA"),
    ([{"step_id": "S1", "status": "EXECUTED"}], [{"id": "a", "status": "OK"}, {"id": "b", "status": "OK"}], "RESOLVED"),
    ([{"step_id": "S1", "status": "EXECUTED"}], [{"id": "a", "status": "OK"}, {"id": "b", "status": "UNKNOWN"}], "IMPROVED_UNCONFIRMED"),
    ([{"step_id": "S1", "status": "FAILED"}], [{"id": "a", "status": "OK"}, {"id": "b", "status": "OK"}], "EXECUTION_FAILED"),
])
def test_restore_requires_success_and_all_required_checks(monkeypatch, executed, after, expected):
    class Table:
        def get_item(self, **kwargs):
            return {"Item": {"results": [{"id": "a", "status": "ABNORMAL"}, {"id": "b", "status": "ABNORMAL"}]}}
    monkeypatch.setattr(mitigation, "table", Table)
    monkeypatch.setattr(mitigation, "journal_put", lambda *a, **kw: None)
    monkeypatch.setattr(mitigation, "step_log", lambda *a, **kw: None)
    assert mitigation.verify({"incident_id": "inc", "exec_results": executed, "after_checks": after})["verdict"] == expected


def _harness_out(text):
    return {"Output": {"Message": {"Content": [{"Text": text}]}}}


def test_verify_contract_violation_requests_one_repair():
    """검증 출력이 JSON 계약을 어기면 버리지 않고 같은 세션에 재요청한다 (MY07 #2 회귀)."""
    bad = reasoning.verify_valid({"id": "H1", "session_id": "inc-verify-h1", "output": _harness_out("조회 결과 요약입니다.")})
    assert bad["valid"] is False and bad["session_id"] == "inc-verify-h1" and "JSON" in bad["repair_message"]
    good = reasoning.verify_valid({"id": "H1", "session_id": "s",
                                   "output": _harness_out('{"id":"H1","status":"supported","evidence_for":[]}')})
    assert good["valid"] is True


def test_statemachine_routes_invalid_verification_to_repair():
    import statemachine
    prompts = {k: "p" for k in ("hypothesize", "verify", "judge", "planner", "postcheck")}
    states = statemachine.build(prompts)["States"]["VerifyHypotheses"]["ItemProcessor"]["States"]
    assert states["VerifyOne"]["Next"] == "VerifyValid"
    assert states["VerifyRoute"]["Default"] == "VerifyRepair"
    assert states["VerifyRepair"]["Arguments"]["Tools"] == []  # 재요청은 도구 없이
    assert states["VerifyRepair"]["End"] is True and states["VerifyDone"]["End"] is True


# ── MY13 회귀: MDL 가설은 MDL 전용 조회 없이 반증되지 않는다 ──

def _mdl_hyp(**kw):
    return {"id": "H2", "case_id": "MY-TS-004", "causal_key": "mdl_holder_trx",
            "statement": "장시간 열린 트랜잭션이 orders2 의 공유 MDL 을 보유해 ALTER 가 대기했다", **kw}


def _mdl_verification(status, tool="get_mysql_locking_details"):
    return {"id": "H2", "status": status, "classification": "root_cause_candidate", "reason": "블로커 없음",
            "evidence_for": [{"tool": tool, "observation": "x"}],
            "evidence_against_checked": [{"tool": tool, "check": "행 잠금 블로커가 있나", "observed": "lock_waits 0",
                                          "outcome": "contradicts"}]}


def test_mdl_refuted_by_row_lock_tool_becomes_inconclusive():
    v, checks = _mdl_verification("refuted"), []
    reasoning._guard_mdl_verification(v, _mdl_hyp(), {"get_mysql_locking_details"}, checks)
    assert v["status"] == "inconclusive"
    assert "get_mysql_metadata_lock_detail" in v["reason"]
    assert any("MDL 가설 반증" in c for c in checks)


def test_mdl_refuted_with_mdl_tool_is_kept():
    v, checks = _mdl_verification("refuted", tool="get_mysql_metadata_lock_detail"), []
    reasoning._guard_mdl_verification(v, _mdl_hyp(), {"get_mysql_metadata_lock_detail"}, checks)
    assert v["status"] == "refuted"
    assert checks == []


def test_mdl_supported_without_holder_lookup_leaves_gap_but_keeps_status():
    v, checks = _mdl_verification("supported"), []
    reasoning._guard_mdl_verification(v, _mdl_hyp(), {"get_top_sql"}, checks)
    assert v["status"] == "supported"
    assert any("MDL 보유자 미확인" in c for c in checks)


@pytest.mark.parametrize("hyp", [
    {"case_id": None, "statement": "metadata lock 대기로 SELECT 가 멈췄다"},
    {"case_id": None, "statement": "ALTER 가 메타데이터 락을 기다린다"},
    {"case_id": None, "causal_key": "mdl_queue", "statement": "DDL 대기열"},
])
def test_mdl_hypothesis_detected_without_case_id(hyp):
    assert reasoning._is_mdl_hypothesis(hyp)


def test_non_mdl_hypothesis_untouched():
    v, checks = _mdl_verification("refuted"), []
    reasoning._guard_mdl_verification(v, {"case_id": "MY-TS-003", "statement": "SLEEP 트랜잭션이 행 잠금을 보유"},
                                      {"get_mysql_locking_details"}, checks)
    assert v["status"] == "refuted"
    assert checks == []


@pytest.mark.parametrize("observed", [
    "include_innodb_status=True 재조회에도 후보 9건 전부 read_view_observed=false, purge_blocker_determination='NOT_DETERMINED'",
    "get_window_top_sql 결과 모든 digest window_calls=0, window_exec_seconds=0.0",
    "status UNKNOWN, note coverage_gap",
])
def test_uninformative_tool_value_is_not_a_contradiction(observed):
    """v5 MY09/MY12 회귀: 설계상 확정값을 안 내는 도구 결과로 정답 가설을 반증하지 않는다."""
    v = {"id": "H1", "status": "refuted", "evidence_against_checked": [
        {"check": "SLEEP 세션이 purge 를 막는가?", "tool": "get_mysql_purge_session_evidence",
         "observed": observed, "outcome": "contradicts"}]}
    checks = []
    reasoning._neutralize_uninformative_counters(v, checks)
    assert v["evidence_against_checked"][0]["outcome"] == "unclear"
    reasoning._enforce_verification(v, {"get_mysql_purge_session_evidence"}, checks)
    assert v["status"] == "inconclusive"


def test_real_contradiction_is_kept():
    v = {"id": "H1", "status": "refuted", "evidence_against_checked": [
        {"check": "CPU 가 HLL 보다 먼저 올랐는가?", "tool": "get_database_insight_metrics",
         "observed": "CPU 18:49 상승, HLL 18:52 상승, window_calls=120", "outcome": "contradicts"}]}
    checks = []
    reasoning._neutralize_uninformative_counters(v, checks)
    assert v["evidence_against_checked"][0]["outcome"] == "contradicts" and checks == []


def test_mdl_tool_is_exposed_to_mysql_sessions():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "gateway" / "src"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import fnmatch
    import tool_registry
    import statemachine
    assert tool_registry.TOOLS["get_mysql_metadata_lock_detail"].func == "get_metadata_lock_detail"
    pats = [p.removeprefix("@dbops/diag___") for p in statemachine.ALLOWED_TOOLS["mysql"]]
    assert any(fnmatch.fnmatch("get_mysql_metadata_lock_detail", p) for p in pats)


# ───────────────────────────── 계획의 필수 설명이 빠졌을 때: Planner 에게 한 번 다시 묻는다 ─────────────────────────────
# 실환경(2026-12-04, PostgreSQL 오래 유지한 잠금 조사 3회 중 1회): 모든 단계에 expected_effect 가 빠져 세션 종료 단계가
# 사람 검토로 내려갔고, 승인 요청 없이 끝났다.

_PG_TARGET = {"engine": "postgresql", "role": "writer", "cluster_id": "shop-apg"}
_VIEW = {"schema_version": 2, "findings": [{"id": "F-H1", "role": "root_cause", "observation_ids": ["O-a"]}],
         "observations": [{"id": "O-a"}]}
_FULL = {"title": "죽은 행 정리", "action": "PG_VACUUM_ANALYZE", "params": {"schema": "workshop_shop", "table": "events"},
         "finding_id": "F-H1", "observation_ids": ["O-a"], "rationale": "죽은 행이 원인", "expected_effect": "죽은 행 감소",
         "pre_validate": ["테이블 확인"], "post_validate": ["n_dead_tup 감소"], "rollback": "되돌릴 필요 없음", "risk": "LOW"}


class _Gate:
    """gate() 가 건드리는 것만 흉내 낸다: 조사 결과 조회, 승인 레코드, 계획 기록, S3."""

    def __init__(self, monkeypatch):
        self.approvals, self.journal, self.s3, self.steps = [], [], [], []
        outer = self

        class Table:
            def get_item(self, Key):
                return {"Item": {"result_view": _VIEW}} if Key["sk"] == "INV" else {}

        class Approvals:
            def put_item(self, Item, ConditionExpression):
                if Item["request_id"] in [a["request_id"] for a in outer.approvals]:
                    raise AssertionError("approval record written twice: " + Item["request_id"])
                outer.approvals.append(Item)

        monkeypatch.setattr(mitigation, "table", lambda: Table())
        monkeypatch.setattr(mitigation, "_approvals", lambda: Approvals())
        monkeypatch.setattr(mitigation, "journal_put", lambda incident, sk, data: self.journal.append((sk, data)))
        monkeypatch.setattr(mitigation, "s3_put_json", lambda key, data: self.s3.append(key))
        monkeypatch.setattr(mitigation, "step_log", lambda incident, name, started, **extra: self.steps.append(extra))
        monkeypatch.setattr(mitigation, "action_enabled", lambda target_id: True)

    @staticmethod
    def output(steps):
        text = steps if isinstance(steps, str) else json.dumps({"incident_id": "INC-1", "summary": "정리", "steps": steps},
                                                               ensure_ascii=False)
        return {"Output": {"Message": {"Content": [{"Text": text}]}}}

    def run(self, steps, attempt=None, first=None):
        event = {"incident_id": "INC-1", "target": _PG_TARGET, "harness_output": self.output(steps)}
        if attempt is not None:
            event["attempt"] = attempt
        if first is not None:
            event["fallback_output"] = self.output(first)
        return mitigation.gate(event)


def test_gate_asks_the_planner_once_when_only_descriptions_are_missing(monkeypatch):
    fake = _Gate(monkeypatch)
    bare = {k: v for k, v in _FULL.items() if k not in ("expected_effect", "post_validate")}
    first = fake.run([bare, {"action": "HUMAN_PROCEDURE", "title": "설정 검토", "params": {}}], attempt=1)
    # 아무것도 확정하지 않는다: 승인 레코드도 계획 기록도 없다 (둘째 게이트가 같은 ID 로 만든다)
    assert first["executable_steps"] == [] and first["human_steps"] == [] and fake.approvals == []
    assert [sk for sk, _ in fake.journal] == [] and fake.s3 == ["journal/INC-1/plan/plan-attempt1.json"]
    assert fake.steps == [{"repair": 1, "missing": ["expected_effect", "post_validate"]}]
    message = first["repair_message"]
    assert "S1 (PG_VACUUM_ANALYZE, 죽은 행 정리): expected_effect, post_validate" in message
    assert "S2" not in message                                   # 사람 절차는 다시 묻지 않는다
    assert "action, params, finding_id, observation_ids 는 그대로" in message
    # 다시 온 계획: 이번에는 그대로 분류하고 승인 레코드를 만든다
    second = fake.run([_FULL, {"action": "HUMAN_PROCEDURE", "title": "설정 검토", "params": {}}], attempt=2)
    assert "repair_message" not in second
    assert [s["step_id"] for s in second["executable_steps"]] == ["S1"] and len(second["human_steps"]) == 1
    assert [a["request_id"] for a in fake.approvals] == ["INC-1-S1"]
    assert [sk for sk, _ in fake.journal] == ["PLAN"] and fake.s3[-1] == "journal/INC-1/plan/plan.json"


def test_gate_keeps_the_step_for_people_when_the_second_plan_is_still_incomplete(monkeypatch):
    fake = _Gate(monkeypatch)
    bare = {k: v for k, v in _FULL.items() if k != "expected_effect"}
    second = fake.run([bare], attempt=2)                          # 두 번 묻지 않는다
    assert "repair_message" not in second and second["executable_steps"] == [] and fake.approvals == []
    assert "필수 조치 설명 누락: expected_effect" in second["human_steps"][0]["gate"]["reason"]
    # 예전 상태 머신 (attempt 를 넘기지 않는다) 도 전과 같다
    fake2 = _Gate(monkeypatch)
    old = fake2.run([bare])
    assert "repair_message" not in old and len(old["human_steps"]) == 1


def test_gate_does_not_ask_again_for_anything_but_missing_descriptions(monkeypatch):
    fake = _Gate(monkeypatch)
    # 근거 연결이 틀린 단계, 카탈로그에 없는 조치, 사람 절차: 다시 물어서 고칠 일이 아니다
    steps = [{**_FULL, "finding_id": "F-unknown"}, {**_FULL, "action": "PG_DROP_TABLE"},
             {"action": "HUMAN_PROCEDURE", "title": "설정 검토", "params": {}}]
    out = fake.run(steps, attempt=1)
    assert "repair_message" not in out
    assert [s["gate"]["class"] for s in out["human_steps"]] == ["human", "human"] and len(out["blocked_steps"]) == 1
    # 다 갖춘 계획은 첫 시도에서 바로 승인 대기로 간다
    fake2 = _Gate(monkeypatch)
    full = fake2.run([_FULL], attempt=1)
    assert "repair_message" not in full and len(full["executable_steps"]) == 1 and len(fake2.approvals) == 1


def test_missing_fields_names_every_empty_description():
    assert mitigation._missing_fields(_FULL) == []
    step = {**_FULL, "rationale": " ", "rollback": None, "pre_validate": [""], "post_validate": "문자열"}
    assert mitigation._missing_fields(step) == ["rationale", "rollback", "pre_validate", "post_validate"]
    assert mitigation._plan_evidence_error(step, _VIEW) == "필수 조치 설명 누락: rationale"
    assert mitigation._plan_evidence_error({**_FULL, "pre_validate": []}, _VIEW) == "필수 조치 검증 기준 누락: pre_validate"


def test_statemachine_routes_an_incomplete_plan_to_one_repair():
    import statemachine  # noqa: PLC0415
    states = statemachine.build({name: name for name in ("hypothesize", "verify", "judge", "planner", "postcheck")})["States"]
    assert states["Gate"]["Arguments"]["Payload"]["attempt"] == 1
    assert states["Plan"]["Assign"]["plan_output"] == "{% $states.result %}"
    route = states["RouteGate"]["Choices"]
    assert route[0] == {"Condition": "{% $exists($gate.repair_message) %}", "Next": "PlanRepair"}      # 승인 대기보다 먼저 본다
    assert route[1]["Next"] == "WaitApproval" and states["RouteGate"]["Default"] == "Report"
    repair = states["PlanRepair"]
    assert repair["Arguments"]["Messages"][0]["Content"][0]["Text"] == "{% $gate.repair_message %}"
    assert repair["Arguments"]["RuntimeSessionId"] == states["Plan"]["Arguments"]["RuntimeSessionId"]   # 같은 Planner 세션
    assert repair["Arguments"]["SystemPrompt"] == states["Plan"]["Arguments"]["SystemPrompt"]
    assert repair["Arguments"]["AllowedTools"] == [] and repair["Arguments"]["Tools"] == []
    assert repair["Next"] == "Gate2" and repair["Catch"] == [{"ErrorEquals": ["States.ALL"], "Next": "Gate2"}]
    # 다시 묻는 호출이 실패해도 처음 계획으로 둘째 게이트를 돈다 (plan_output 은 Plan 이 넣어 둔 값 그대로)
    gate2 = states["Gate2"]["Arguments"]["Payload"]
    assert gate2["attempt"] == 2 and gate2["harness_output"] == "{% $plan_output %}"
    # 둘째 게이트는 처음 계획도 함께 받는다: 다시 받은 답을 쓸 수 없을 때 그것으로 분류한다
    assert gate2["fallback_output"] == "{% $first_plan_output %}"
    assert states["Plan"]["Assign"]["first_plan_output"] == "{% $states.result %}"
    assert "first_plan_output" not in states["PlanRepair"]["Assign"]          # 다시 물은 답이 처음 계획을 덮어쓰지 않는다
    assert states["Gate2"]["Next"] == "RouteGate2"
    assert [c["Next"] for c in states["RouteGate2"]["Choices"]] == ["WaitApproval"] and states["RouteGate2"]["Default"] == "Report"


@pytest.mark.parametrize("reply", ["죄송합니다. 계획을 다시 작성하겠습니다.", [], ["S1 을 고쳤습니다"],
                                   [{**_FULL, "params": "schema=workshop_shop"}]])
def test_gate_uses_the_first_plan_when_the_reply_to_the_repair_request_is_unusable(monkeypatch, reply):
    """검토에서 나온 것 (2026-12-04): 다시 묻기 전의 계획에서 승인받을 수 있던 단계를 다시 묻기 때문에 잃으면 안 된다."""
    fake = _Gate(monkeypatch)
    bare = {k: v for k, v in _FULL.items() if k != "rollback"}
    first = [_FULL, {**bare, "title": "통계 갱신"}]                     # S1 은 온전하고 S2 만 설명이 빠졌다
    assert "repair_message" in fake.run(first, attempt=1) and fake.approvals == []
    out = fake.run(reply, attempt=2, first=first)
    assert out.get("plan_valid", True) is not False
    assert [s["step_id"] for s in out["executable_steps"]] == ["S1"]                  # 처음 계획의 S1 이 승인 대기로 간다
    assert [a["request_id"] for a in fake.approvals] == ["INC-1-S1"]
    assert "필수 조치 설명 누락: rollback" in out["human_steps"][0]["gate"]["reason"]
    assert [sk for sk, _ in fake.journal] == ["PLAN"]
    assert any("first_plan_used" in extra for extra in fake.steps)


def test_gate_prefers_a_usable_repaired_plan_and_needs_no_first_plan(monkeypatch):
    fake = _Gate(monkeypatch)
    bare = {k: v for k, v in _FULL.items() if k != "rollback"}
    out = fake.run([_FULL, _FULL], attempt=2, first=[_FULL, bare])
    assert [s["step_id"] for s in out["executable_steps"]] == ["S1", "S2"] and out["human_steps"] == []
    assert not any("first_plan_used" in extra for extra in fake.steps)
    # 처음 계획도 쓸 수 없으면 전과 같다: 계획 없음
    fake2 = _Gate(monkeypatch)
    none = fake2.run("계획 없음", attempt=2, first="처음에도 없음")
    assert none["plan_valid"] is False and fake2.approvals == []
    # 처음 계획을 주지 않는 호출 (예전 상태 머신) 은 전과 같이 오류를 그대로 낸다
    fake3 = _Gate(monkeypatch)
    with pytest.raises(Exception):
        fake3.run(["S1 을 고쳤습니다"], attempt=2)
    # 다시 받은 계획이 처음 계획만큼 승인 단계를 내면 다시 받은 계획을 쓴다 (설명을 채운 쪽)
    fake4 = _Gate(monkeypatch)
    same = fake4.run([{**_FULL, "rationale": "다시 쓴 근거"}], attempt=2, first=[_FULL])
    assert same["executable_steps"][0]["rationale"] == "다시 쓴 근거"
    assert not any("first_plan_used" in extra for extra in fake4.steps)
