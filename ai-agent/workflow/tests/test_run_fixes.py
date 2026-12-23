"""v4 테스트에서 찾은 실행 경로 버그 회귀 시험.

  1) finalize.parse: DynamoDB 에서 온 Decimal 이 Planner 입력 직렬화를 깨뜨려 조사가 실패로 끝남 (PG11 R2)
  2) executor: 조치 계정에 스키마 USAGE 가 없으면 VACUUM 이 ERROR 로 끝나고 이유가 리포트에 안 보임 (3/3 실패)
"""

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "workflow" / "src"))
import finalize  # noqa: E402
import reasoning  # noqa: E402


class _Tbl:
    def get_item(self, Key):
        return {"Item": {"target": {"cluster_id": "pg", "engine": "postgresql", "port": Decimal("5432")}}}


def test_parse_planner_message_survives_decimal(monkeypatch):
    doc = {"verdict": "root_cause_found", "root_cause": {"hypothesis_id": "H1"},
           "hypotheses": [{"id": "H1", "status": "supported", "role": "root_cause",
                           "evidence_against_checked": [{"check": "c", "observed": Decimal("0.9671")}]}]}
    monkeypatch.setattr(finalize, "load_cases", lambda e: [])
    monkeypatch.setattr(finalize, "validate", lambda d, i, c: [])
    monkeypatch.setattr(finalize, "s3_put_json", lambda *a, **k: "s3://b/k")
    monkeypatch.setattr(finalize, "journal_put", lambda *a, **k: None)
    monkeypatch.setattr(finalize, "table", lambda: _Tbl())
    monkeypatch.setattr(finalize, "catalog_for", lambda e: [])
    monkeypatch.setattr(reasoning, "enforce_final", lambda d, i: [])
    monkeypatch.setattr(reasoning, "merge_rejected", lambda d, i: d)
    monkeypatch.setattr(reasoning, "result_view", lambda d: {"schema_version": 2, "findings": [],
                                                             "observations": [{"value": Decimal("1.5")}]})
    out = finalize.parse({"incident_id": "INC-20261111T000000Z-0000abcd", "engine": "postgresql",
                          "harness_output": {"Output": {"Message": {"Content": [{"Text": json.dumps(
                              {k: (v if k != "hypotheses" else []) for k, v in doc.items()})}]}}}})
    assert out["valid"] and "planner_message" in out
    json.loads(out["planner_message"])


# ───────────────────────────── executor ─────────────────────────────

@pytest.fixture
def executor(monkeypatch):
    pytest.importorskip("psycopg2")
    pytest.importorskip("strands")
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.syspath_prepend(str(ROOT / "executor" / "src"))
    import executor as ex  # noqa: PLC0415
    monkeypatch.setattr(ex.action_guard, "bind_target", lambda *a, **k: None)
    return ex


def _step():
    return {"step": {"step_id": "S1", "action": "PG_VACUUM_ANALYZE", "approval_id": "A",
                     "params": {"schema": "workshop_12", "table": "space_a"}},
            "target": {"engine": "postgresql", "cluster_id": "pg"}, "incident_id": "INC"}


def test_vacuum_blocked_without_schema_usage(executor, monkeypatch):
    monkeypatch.setattr(executor, "_pg_table_state", lambda s, t: {"exists": True, "schema_usage": False})
    out = executor.lambda_handler(_step(), None)
    assert out["status"] == "BLOCKED" and "USAGE" in out["reason"]


def _mysql_step(action="MY_ANALYZE_TABLE"):
    return {"incident_id": "inc-1", "target": {"engine": "mysql", "cluster_id": "shop-mysql"},
            "step": {"step_id": "s1", "action": action, "params": {"schema": "orders", "table": "items"},
                     "approval_id": "appr-1"}}


def test_mysql_table_action_says_when_the_schema_is_not_visible_to_the_action_account(executor, monkeypatch):
    # the action account has rights on the schemas that existed when it was made: a later schema is not visible to it
    monkeypatch.setattr(executor, "_my_table_state", lambda s, tb: {"exists": False, "schema_visible": False})
    out = executor.lambda_handler(_mysql_step(), None)
    assert out["status"] == "BLOCKED"
    assert "orders" in out["reason"] and "권한이 없습니다" in out["reason"] and "DB 계정 부트스트랩 다시 실행" in out["reason"]


def test_mysql_table_action_on_a_missing_table_in_a_visible_schema_is_skipped_as_before(executor, monkeypatch):
    monkeypatch.setattr(executor, "_my_table_state", lambda s, tb: {"exists": False, "schema_visible": True})
    out = executor.lambda_handler(_mysql_step(), None)
    assert out["status"] == "SKIPPED" and "테이블이 없습니다" in out["reason"]


def test_vacuum_blocked_without_schema_usage_tells_how_to_get_it(executor, monkeypatch):
    monkeypatch.setattr(executor, "_pg_table_state", lambda s, t: {"exists": True, "schema_usage": False})
    out = executor.lambda_handler(_step(), None)
    assert out["status"] == "BLOCKED" and "DB 계정 부트스트랩 다시 실행" in out["reason"]


def test_tool_error_is_surfaced_as_reason(executor, monkeypatch):
    import tools.db_action_tools as t  # noqa: PLC0415
    monkeypatch.setattr(executor, "_pg_table_state", lambda s, tb: {"exists": True, "schema_usage": True})
    monkeypatch.setattr(t, "run_vacuum", lambda *a, **k: {"status": "ERROR", "error": "boom from psycopg2"})
    out = executor.lambda_handler(_step(), None)
    assert out["status"] == "ERROR" and out["reason"] == "boom from psycopg2"


# ───────────────────────────── 조치 후 확인 ─────────────────────────────

import mitigation  # noqa: E402

VAC_OK = {"step_id": "S1", "action": "PG_VACUUM_ANALYZE", "status": "EXECUTED",
          "before": {"n_dead_tup": 400000, "last_vacuum": None},
          "after": {"n_dead_tup": 12, "last_vacuum": "2026-11-11T15:21:04Z"}}


def test_action_checks_vacuum_pass_and_fail():
    ok = mitigation.action_checks([VAC_OK])
    assert [c["outcome"] for c in ok] == ["PASS", "PASS"] and "400,000 → 12" in ok[0]["actual"]
    bad = mitigation.action_checks([{**VAC_OK, "after": {"n_dead_tup": 399000, "last_vacuum": None}}])
    assert bad[0]["outcome"] == "FAIL" and bad[1]["outcome"] == "UNKNOWN"


def test_action_checks_failed_step_and_terminate():
    c = mitigation.action_checks([{"step_id": "S2", "action": "PG_TERMINATE_BACKEND", "status": "SKIPPED",
                                   "reason": "대상 세션이 이미 없습니다"}])
    assert c[0]["outcome"] == "FAIL" and "SKIPPED" in c[0]["actual"]
    t = mitigation.action_checks([{"step_id": "S1", "action": "PG_TERMINATE_BACKEND", "status": "EXECUTED",
                                   "before": {"exists": True}, "after": {"exists": False}}])
    assert t[0]["outcome"] == "PASS"


def test_postcheck_input_only_executed_steps():
    approved = [{"step_id": "S1", "action": "PG_VACUUM_ANALYZE", "post_validate": ["n_dead_tup 감소"]},
                {"step_id": "S2", "action": "PG_TERMINATE_BACKEND", "post_validate": ["세션 없음"]}]
    r = mitigation.postcheck_input({"incident_id": "INC", "target": {"cluster_id": "pg"}, "approved": approved,
                                    "exec_results": [VAC_OK, {"step_id": "S2", "status": "SKIPPED"}]})
    msg = json.loads(r["message"])
    assert r["run"] and r["session_id"] == "INC-postcheck"
    assert [s["step_id"] for s in msg["executed_steps"]] == ["S1"]
    assert mitigation.postcheck_input({"incident_id": "INC", "approved": approved, "exec_results": []}) == {"run": False}


def _out(doc):
    return {"Output": {"Message": {"Content": [{"Text": json.dumps(doc, ensure_ascii=False)}]}}}


class _VerifyTable:
    def __init__(self):
        self.put = {}

    def get_item(self, Key):
        return {"Item": {"results": [{"id": "HC-PG-DEADTUP", "status": "ABNORMAL", "value": 0.97}]}}


def _verify(monkeypatch, post_doc, used):
    saved = {}
    monkeypatch.setattr(mitigation, "table", lambda: _VerifyTable())
    monkeypatch.setattr(mitigation, "journal_put", lambda i, sk, item: saved.setdefault(sk, item))
    monkeypatch.setattr(mitigation, "step_log", lambda *a, **k: None)
    monkeypatch.setattr(reasoning, "_tools_by_phase", lambda i, rows=None: {"postcheck": used})
    mitigation.verify({"incident_id": "INC", "exec_results": [VAC_OK],
                       "after_checks": [{"id": "HC-PG-DEADTUP", "status": "OK", "value": 0.01}],
                       "postcheck_output": _out(post_doc) if post_doc else None})
    return saved["VERIFY"]


def test_verify_resolved_with_agent_postcheck(monkeypatch):
    v = _verify(monkeypatch, {"summary": "회수됨", "checks": [
        {"step_id": "S1", "criterion": "n_dead_tup 감소", "tool": "get_pg_relation_statistics",
         "observed": "n_dead_tup=0", "outcome": "pass"}]}, {"get_pg_relation_statistics"})
    assert v["verdict"] == "RESOLVED" and v["postcheck"]["checks"][0]["outcome"] == "pass"
    assert len(v["action_checks"]) == 2


def test_verify_downgrades_when_postcheck_fails_and_unused_tool_is_unclear(monkeypatch):
    v = _verify(monkeypatch, {"checks": [
        {"step_id": "S1", "criterion": "a", "tool": "get_pg_relation_statistics", "observed": "그대로", "outcome": "fail"},
        {"step_id": "S1", "criterion": "b", "tool": "get_pg_locks", "observed": "x", "outcome": "pass"}]},
        {"get_pg_relation_statistics"})
    assert v["verdict"] == "IMPROVED_UNCONFIRMED"
    assert v["postcheck"]["checks"][1]["outcome"] == "unclear" and v["postcheck"]["checks"][1]["unverified"]


def test_verify_without_postcheck_still_works(monkeypatch):
    v = _verify(monkeypatch, None, set())
    assert v["verdict"] == "RESOLVED" and v["postcheck"]["state"] == "skipped"


def test_statemachine_postcheck_wiring():
    import statemachine  # noqa: PLC0415
    st = statemachine.build({k: k for k in ("hypothesize", "verify", "judge", "planner", "postcheck")})["States"]
    assert st["Execute"]["Next"] == "ActionCheck" and st["ActionCheck"]["Next"] == "WaitVerify"
    assert st["VerifyChecks"]["Next"] == "PostcheckInput"
    assert st["RoutePostcheck"]["Default"] == "Verify" and st["Postcheck"]["Next"] == "Verify"
    assert st["Postcheck"]["Arguments"]["AllowedTools"] == statemachine._ALLOWED_EXPR   # 읽기 전용 진단 도구만
    assert st["Verify"]["Arguments"]["Payload"]["postcheck_output"] == "{% $postcheck_output %}"
    # 실행(Execute) 으로 가는 길은 여전히 승인 하나뿐
    trans = lambda s: [s.get("Next"), s.get("Default"), *[c.get("Next") for c in s.get("Choices", [])]]  # noqa: E731
    assert [n for n, s in st.items() if "Execute" in trans(s)] == ["RouteApproval"]


# ───────────────────────────── executor: PostgreSQL 의 데이터베이스 ─────────────────────────────
# PostgreSQL 테이블 · 인덱스 조치는 승인된 단계의 database 인자가 가리키는 데이터베이스에서 실행한다 (없으면 postgres).

def _bound_with(executor, monkeypatch, event):
    seen = {}
    monkeypatch.setattr(executor.action_guard, "bind_target", lambda *a, **k: seen.update(args=a, kwargs=k))
    monkeypatch.setattr(executor, "_pg_table_state", lambda s, t: {"exists": True, "schema_usage": False})
    monkeypatch.setattr(executor, "_my_table_state", lambda s, t: {"exists": False, "schema_visible": False})
    seen["out"] = executor.lambda_handler(event, None)
    return seen


def test_executor_connects_to_the_database_of_the_approved_step(executor, monkeypatch):
    event = _step()
    event["step"]["params"]["database"] = "appdb"
    seen = _bound_with(executor, monkeypatch, event)
    assert seen["args"] == ("pg", "postgresql") and seen["kwargs"] == {"incident_id": "INC", "database": "appdb"}
    assert "허용되지 않는 인자" not in str(seen["out"].get("reason"))            # database 는 받는 인자다


def test_executor_uses_the_default_database_without_one_and_never_for_mysql(executor, monkeypatch):
    assert _bound_with(executor, monkeypatch, _step())["kwargs"] == {"incident_id": "INC", "database": None}
    event = _mysql_step()
    event["step"]["params"]["database"] = "appdb"          # MySQL 조치에는 없는 인자다: 결속하기 전에 거절한다
    seen = _bound_with(executor, monkeypatch, event)
    assert seen["out"]["status"] == "BLOCKED" and "database" in seen["out"]["reason"] and "kwargs" not in seen


def test_executor_refuses_a_database_name_that_is_not_one(executor, monkeypatch):
    event = _step()
    event["step"]["params"]["database"] = "app db;--"
    seen = _bound_with(executor, monkeypatch, event)
    assert seen["out"]["status"] == "BLOCKED" and "database" in seen["out"]["reason"] and "kwargs" not in seen
