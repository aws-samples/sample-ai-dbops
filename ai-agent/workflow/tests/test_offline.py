"""
AWS 없이 돌리는 계약·안전 시험 (pytest).

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests

범위
  - 진입점 입력 계약 (콘솔, T1 FR-IN-03, CloudWatch 알람 FR-IN-02)
  - 정책 게이트 분류 (FR-GATE-01~03): 무승인 실행 분류가 없음, 인젝션·엔진 불일치·reader·차단 범주
  - findings[] 결정론 (FR-RPT-05)
  - 상태 머신 정적 검사: 모든 전이 대상 존재, Execute 로 가는 전이는 RouteApproval 하나 (FR-GATE-01)
  - 승인 hash 계산이 security/action_guard 와 같음 (FR-APR-02)
"""

import json
import os
import sys
from pathlib import Path

import pytest

# AWS 호출 없이 모듈만 불러오도록 더미 자격 증명/리전
FAKE_AWS_CREDENTIAL = "test"  # 더미 자격 증명 값 (실제 키가 아니다)
os.environ.update({"AWS_ACCESS_KEY_ID": FAKE_AWS_CREDENTIAL, "AWS_SECRET_ACCESS_KEY": FAKE_AWS_CREDENTIAL, "AWS_REGION": "us-east-1",
                   "ACCOUNT_ID": "123456789012"})
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_DEFAULT_PROFILE", None)

WF = Path(__file__).resolve().parents[1]
AGENT = WF.parent
sys.path[:0] = [str(WF / "src"), str(WF)]

import actions  # noqa: E402
import common  # noqa: E402
import finalize  # noqa: E402
import intake  # noqa: E402
import mitigation  # noqa: E402
import statemachine  # noqa: E402

PG = "integrated-db-monitoring-postgresql-cluster"
TARGETS = {PG: {}, "integrated-db-monitoring-valkey-cluster": {}}
WRITER = {"engine": "postgresql", "role": "writer", "cluster_id": PG}


@pytest.fixture(autouse=True)
def _no_aws(monkeypatch):
    # 인스턴스 → 클러스터 변환은 RDS 조회 대신 이름 규칙으로 대체
    monkeypatch.setattr(intake, "_resolve_target_id", lambda i, t: PG if "postgresql" in i else i)


# ── 진입점 계약 ──
def test_entry_console():
    assert intake._entry({"target_id": PG, "symptom": "느림"}, TARGETS) == (PG, "느림", "manual")


def test_entry_t1_contract():
    t, symptom, src = intake._entry({"db_identifier": "integrated-db-monitoring-postgresql-writer",
                                     "server_id": "x", "collection_interval": "60", "mode": "report_only"}, TARGETS)
    assert (t, src) == (PG, "t1") and "report_only" in symptom


def test_entry_cloudwatch_alarm():
    alarm = {"alarmName": "aiops-pg-cpu", "state": {"value": "ALARM", "reason": "Threshold crossed"},
             "configuration": {"metrics": [{"metricStat": {"metric": {
                 "dimensions": {"DBInstanceIdentifier": "integrated-db-monitoring-postgresql-reader-1"}}}}]}}
    t, symptom, src = intake._entry({"alarm": alarm}, TARGETS)
    assert (t, src) == (PG, "cloudwatch_alarm") and "aiops-pg-cpu" in symptom


# ── 정책 게이트 ──
@pytest.mark.parametrize("step,expected", [
    ({"action": "PG_VACUUM_ANALYZE", "params": {"schema": "workshop_09", "table": "bloat_target"}}, "approval_required"),
    ({"action": "PG_ANALYZE", "params": {"schema": "a", "table": "b"}}, "approval_required"),   # LOW 도 승인 필요
    ({"action": "PG_VACUUM_ANALYZE", "params": {"schema": "a;drop", "table": "t"}}, "blocked"),
    ({"action": "PG_VACUUM_ANALYZE", "params": {"schema": "a", "table": "t", "extra": 1}}, "blocked"),
    ({"action": "MY_ANALYZE_TABLE", "params": {"schema": "a", "table": "b"}}, "blocked"),     # 엔진 불일치
    ({"action": "PG_DROP_TABLE", "params": {}}, "blocked"),                                    # 카탈로그 밖
    ({"action": "HUMAN_PROCEDURE", "title": "TRUNCATE 로그 테이블"}, "blocked"),               # 차단 범주
    ({"action": "HUMAN_PROCEDURE", "title": "work_mem 상향 검토"}, "human"),
    ({"action": "PG_CREATE_INDEX_CONCURRENTLY",
      "params": {"schema": "s", "table": "t", "index_name": "i", "columns": ["c"]}}, "human"),  # OPEN-09
])
def test_gate_classification(step, expected):
    cls, _ = mitigation._classify(step, WRITER)
    assert cls == expected


def test_gate_blocks_reader_target():
    cls, _ = mitigation._classify({"action": "PG_ANALYZE", "params": {"schema": "a", "table": "b"}},
                                  {**WRITER, "role": "reader"})
    assert cls == "blocked"


def test_gate_turns_steps_into_human_procedures_on_a_target_without_an_action_account(tmp_path, monkeypatch):
    """모니터링하는 DB 를 조사하는 배포: 조치 계정을 만든 DB (빌드할 때 넣은 목록) 가 아니면 실행 단계를 만들지 않는다.
    목록 파일이 없는 배포(접두사 방식)는 전과 같다."""
    step = {"action": "PG_VACUUM_ANALYZE", "params": {"schema": "shop", "table": "orders"}}
    single = {**WRITER, "role": "single", "cluster_id": None, "instance_id": "shop-pg17"}
    assert mitigation._classify(step, single)[0] == "approval_required"                 # 목록 파일 없음
    monkeypatch.setattr(common, "_CONFIG_DIR", tmp_path)
    (tmp_path / "action_targets.json").write_text(json.dumps({"targets": ["shop-pg17"]}), encoding="utf-8")
    assert mitigation._classify(step, single)[0] == "approval_required"
    cls, reason = mitigation._classify(step, {**single, "instance_id": "shop-pg16"})
    assert cls == "human" and "조치 계정이 없습니다" in reason
    assert mitigation._classify(step, {**WRITER, "cluster_id": "shop-apg"})[0] == "human"
    # 사람 절차 · 차단 분류는 그대로다 (조치 계정과 무관)
    assert mitigation._classify({"action": "HUMAN_PROCEDURE", "title": "설정 검토"}, {**single, "instance_id": "shop-pg16"})[0] == "human"
    assert mitigation._classify(step, {**single, "instance_id": "shop-pg16", "role": "replica"})[0] == "blocked"
    (tmp_path / "action_targets.json").write_text(json.dumps({"targets": []}), encoding="utf-8")      # 진단만 하는 배포
    assert mitigation._classify(step, single)[0] == "human"


def test_gate_never_auto():
    # 어떤 조치도 승인 없이 실행되는 분류를 받지 않는다
    classes = {mitigation._classify({"action": a, "params": {}}, WRITER)[0] for a in actions.ACTIONS}
    assert classes <= {"approval_required", "human", "blocked"}


def test_numeric_string_pid_normalized_but_injection_kept():
    assert actions.normalize_params("PG_TERMINATE_BACKEND", {"pid": "123"}) == {"pid": 123}
    # 인덱스 컬럼을 문자열로 쓴 계획도 실행 단계가 된다 (2026-12-01 라이브: columns='customer_id' 로 차단됨)
    fixed = actions.normalize_params("MY_ADD_INDEX_INPLACE", {"schema": "s", "table": "t", "index_name": "i", "columns": "a, b"})
    assert fixed["columns"] == ["a", "b"]
    assert actions.normalize_params("MY_ADD_INDEX_INPLACE", {"columns": ["a"]})["columns"] == ["a"]
    p = actions.normalize_params("PG_TERMINATE_BACKEND", {"pid": "1; select"})
    assert actions.validate_params("PG_TERMINATE_BACKEND", p)


# ── findings ──
def test_findings_deterministic():
    doc = {"hypotheses": [{"id": "H1", "status": "supported", "role": "root_cause", "case_id": "PG-TS-030",
                           "statement": "bloat", "children": []},
                          {"id": "H2", "status": "refuted", "role": "rejected", "case_id": "PG-TS-006"}],
           "recommendations": [{"action_id": "PG-TS-030-A01", "title": "VACUUM"}]}
    a = finalize.findings("INC-1", {"target_id": "pg"}, doc)
    b = finalize.findings("INC-2", {"target_id": "pg"}, doc)
    assert [f["issue_key"] for f in a] == [f["issue_key"] for f in b] == ["pg:PG-TS-030"]
    assert a[0]["severity"] == "high" and a[0]["recommendation"] == "VACUUM"


# ── 상태 머신 정적 검사 ──
def _transitions(state: dict) -> list[str]:
    nxt = [state.get("Next"), state.get("Default")]
    nxt += [c.get("Next") for c in state.get("Choices", []) + state.get("Catch", [])]
    return [n for n in nxt if n]


def test_statemachine_transitions_and_single_path_to_execute():
    st = statemachine.build({k: k for k in ("hypothesize", "verify", "judge", "planner", "postcheck")})["States"]
    for name, s in st.items():
        for t in _transitions(s):
            assert t in st, f"{name} → {t} 없음"
    into_execute = [n for n, s in st.items() if "Execute" in _transitions(s)]
    assert into_execute == ["RouteApproval"]
    # RouteApproval 은 승인 결과(approval.approved)로만 Execute 로 간다
    cond = st["RouteApproval"]["Choices"][0]["Condition"]
    assert "$approval.approved" in cond
    # Harness 단계에는 재시도가 Throttling 외에 없다
    # 전부 반증 시 재검증: 검증 결과는 변수로 넘어가고, 재검증 경로는 모두 JudgeInput 으로 합류한다
    assert st["VerifyHypotheses"]["Next"] == "ReverifyCheck"
    assert st["JudgeInput"]["Arguments"]["Payload"]["results"] == "{% $verify_results %}"
    assert st["RouteReverify"]["Default"] == "JudgeInput" and st["ReverifyMerge"]["Next"] == "JudgeInput"
    assert st["Reverify"]["Arguments"]["AllowedTools"] == statemachine._ALLOWED_EXPR
    for state in (st["Hypothesize"], st["Judge"], st["Plan"], st["Reverify"],
                  st["VerifyHypotheses"]["ItemProcessor"]["States"]["VerifyOne"]):
        errs = {e for r in state.get("Retry", []) for e in r["ErrorEquals"]}
        assert errs <= {"BedrockAgentCore.ThrottlingException"}
    # 판정·계획 단계는 도구가 없다, 가설 생성·검증은 읽기 전용 Gateway(@dbops)만
    assert st["Judge"]["Arguments"]["AllowedTools"] == [] and st["Plan"]["Arguments"]["AllowedTools"] == []
    # 가설·검증 세션은 이 엔진의 Gateway 도구만 연다 (도구 정의 토큰 절감). 내장 shell/file 도구는 열리지 않는다
    expr = st["VerifyHypotheses"]["ItemProcessor"]["States"]["VerifyOne"]["Arguments"]["AllowedTools"]
    assert expr == st["Hypothesize"]["Arguments"]["AllowedTools"] == statemachine._ALLOWED_EXPR
    for engine, pats in statemachine.ALLOWED_TOOLS.items():
        assert pats and all(p.startswith("@dbops/diag___") for p in pats), engine
    assert "@dbops/diag___get_pg_*" in statemachine.ALLOWED_TOOLS["postgresql"]
    assert not any("mysql" in p for p in statemachine.ALLOWED_TOOLS["postgresql"])
    # 검증 결과는 반드시 JudgeInput(결정론 강등)을 거쳐 Judge 로 간다
    assert st["VerifyHypotheses"]["Next"] == "ReverifyCheck" and st["JudgeInput"]["Next"] == "Judge"
    assert [n for n, s in st.items() if "Judge" in _transitions(s)] == ["JudgeInput"]
    assert "Retry" not in st["Execute"]["ItemProcessor"]["States"]["ExecuteStep"]


# ── 승인 hash 일치 ──
def test_params_hash_parity_with_action_guard():
    sys.path.insert(0, str(AGENT))
    sys.path.insert(0, str(AGENT / "gateway" / "src"))   # strands 스텁
    from security.action_guard import params_hash as guard_hash
    for name, spec in actions.ACTIONS.items():
        sample = {k: (1 if chk is actions._pos_int else ["a"] if k == "columns" else "x")
                  for k, (chk, _) in spec["params"].items()}
        g = spec["guard_params"](sample)
        assert actions.params_hash(spec["policy_action"], "db", g) == guard_hash(spec["policy_action"], "db", g), name
