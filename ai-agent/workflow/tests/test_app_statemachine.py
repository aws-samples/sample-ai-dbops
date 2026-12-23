"""
상태 머신의 애플리케이션 분기(App*) 정적 시험 (AWS 호출 없음).

  cd ai-agent/workflow && ../gateway/.venv/bin/python -m pytest -q tests

범위
  - 분기는 DB 상태 22개(+ Map 내부 7개)의 복제이고 이름이 겹치지 않는다
  - 복제한 상태는 전이 대상, system prompt, 도구 목록만 다르다 (세션 ID·반복 수·시간 제한은 DB 상태와 같다)
  - 분기에서 조치 계획·승인·실행 상태에 닿는 길이 없다. 분기 밖으로는 Report / FailReport / Failed 만 닿는다
  - 애플리케이션 세션은 appsignals___ 도구만, DB 세션은 diag___ 도구만 받는다
  - 기존 상태에 들어가는 변경은 RouteIntake.Choices[0] 하나
  - 전제가 깨지면(이름 충돌, 모르는 프롬프트, 도구 목록 누락 등) 빌드가 실패한다
"""

import copy
import json
import sys
from pathlib import Path

import pytest

WF = Path(__file__).resolve().parents[1]
FIXTURES = WF / "tests" / "fixtures_app"
sys.path[:0] = [str(WF / "src"), str(WF), str(FIXTURES)]

import app_testkit as kit  # noqa: E402

kit.set_test_env()

import handler  # noqa: E402
import statemachine as sm  # noqa: E402

P, A = kit.db_prompts(), kit.app_prompts()
CLONED = ("HealthCheck", "Summarize", "Context", "HypInput", "Hypothesize", "ParseHyp", "CheckHyp", "RepairHyp",
          "ParseHyp2", "CheckHyp2", "VerifyHypotheses", "ReverifyCheck", "RouteReverify", "Reverify", "ReverifyMerge",
          "JudgeInput", "Judge", "Parse", "CheckParse", "Repair", "Parse2", "CheckParse2")
INNER = ("RunCheck", "VerifyOne", "VerifyValid", "VerifyRoute", "VerifyDone", "VerifyRepair", "VerifyFailed")
FORBIDDEN = {"Plan", "Gate", "RouteGate", "PlanRepair", "Gate2", "RouteGate2",
             "WaitApproval", "ExpireApproval", "RouteApproval", "Execute", "ActionCheck",
             "WaitVerify", "VerifyChecks", "PostcheckInput", "RoutePostcheck", "Postcheck", "Verify"}
HYP_TOOLS = ["@dbops/appsignals___find_traces", "@dbops/appsignals___get_endpoint_performance",
             "@dbops/appsignals___query_service_metrics"]
VERIFY_TOOLS = HYP_TOOLS + ["@dbops/appsignals___get_xray_trace", "@dbops/appsignals___list_change_events"]
# 복제된 Harness 호출 7개: 상태 이름 → (프롬프트, 도구 목록 또는 None=도구 없음)
HARNESS = {"AppHypothesize": ("hypothesize", HYP_TOOLS), "AppRepairHyp": ("hypothesize", None),
           "AppVerifyOne": ("verify", VERIFY_TOOLS), "AppVerifyRepair": ("verify", None),
           "AppReverify": ("verify", VERIFY_TOOLS), "AppJudge": ("judge", None), "AppRepair": ("judge", None)}
HARNESS_RESOURCE = "arn:aws:states:::bedrockagentcore:invokeHarness"
MITIGATION_STEPS = {"gate", "register_approval", "expire_approval", "action_check", "postcheck_input", "verify"}


@pytest.fixture()
def base():
    return sm.build(P)


@pytest.fixture()
def asl():
    return sm.build_with_app(P, A)


def _inner(state: dict) -> dict:
    return (state.get("ItemProcessor") or {}).get("States") or {}


def _flat(states: dict) -> dict:
    """최상위 + Map 내부 상태를 {이름: 상태} 로 (이름이 겹치면 실패)."""
    out = {}
    for name, state in states.items():
        for n, s in [(name, state), *_inner(state).items()]:
            assert n not in out, f"상태 이름 중복: {n}"
            out[n] = s
    return out


def _transitions(state: dict) -> list[str]:
    nxt = [state.get("Next"), state.get("Default")]
    nxt += [c.get("Next") for c in state.get("Choices", []) + state.get("Catch", [])]
    return [n for n in nxt if n]


def _reach(states: dict, start: str) -> set[str]:
    seen, queue = set(), [start]
    while queue:
        name = queue.pop()
        if name not in seen:
            seen.add(name)
            seen.update(_inner(states[name]))
            queue += _transitions(states[name])
    return seen


def _unrename(value, parent_key=None):
    """App 사본을 원래 이름으로 되돌린다 (시험용 독립 구현: 전이 키와 내부 상태 이름에서 접두사 App 을 뗀다)."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = k[3:] if parent_key == "States" and k.startswith("App") else k
            if k in ("Next", "Default", "StartAt") and isinstance(v, str) and v.startswith("App"):
                out[key] = v[3:]
            else:
                out[key] = _unrename(v, k)
        return out
    if isinstance(value, list):
        return [_unrename(v, parent_key) for v in value]
    return value


# ── 이름과 개수 ──
def test_constants_are_the_specified_literals():
    assert sm.APP_ENGINE == "application"
    assert sm.APP_HYPOTHESIZE_TOOLS == HYP_TOOLS and sm.APP_VERIFY_TOOLS == VERIFY_TOOLS
    assert sm.APP_PHASE_TOOLS == {"AppHypothesize": HYP_TOOLS, "AppVerifyOne": VERIFY_TOOLS, "AppReverify": VERIFY_TOOLS}
    assert sm.APP_CLONED == CLONED and sm.APP_FORBIDDEN == frozenset(FORBIDDEN)
    assert sm.APP_ROUTE_CONDITION == ("{% $states.input.outcome = 'STARTED' and $exists($states.input.target.engine) "
                                      "and $states.input.target.engine = 'application' %}")


def test_branch_adds_22_states_and_all_86_names_are_unique(base, asl):
    assert len(base["States"]) == 47 and len(asl["States"]) == 69         # DB 경로에 PlanRepair · Gate2 · RouteGate2
    assert set(asl["States"]) - set(base["States"]) == {"App" + n for n in CLONED}
    names = sm._all_state_names(asl["States"])
    assert len(names) == 86 and len(set(names)) == 86
    assert set(_flat(asl["States"])) - set(_flat(base["States"])) == {"App" + n for n in CLONED + INNER}
    assert asl["StartAt"] == "Intake"


def test_every_transition_target_exists_in_its_scope(asl):
    top = asl["States"]
    for name, state in top.items():
        for target in _transitions(state):
            assert target in top, f"{name} → {target}"
        inner = _inner(state)
        if inner:
            assert state["ItemProcessor"]["StartAt"] in inner
            for inner_name, inner_state in inner.items():
                assert set(_transitions(inner_state)) <= set(inner), f"{name}.{inner_name}"


# ── 복제 내용 ──
def test_clones_differ_only_in_targets_prompts_and_tools(base, asl):
    for name in CLONED:
        restored = _unrename(asl["States"]["App" + name])
        original = copy.deepcopy(base["States"][name])
        for state, twin in [(original, restored), *[(s, _inner(restored)[n]) for n, s in _inner(original).items()]]:
            # 원본에서 조치 계획으로 가던 전이는 사본에서 Report
            for rule in state.get("Choices", []):
                if rule["Next"] == "RouteVerdict":
                    rule["Next"] = "Report"
            if state.get("Resource") == HARNESS_RESOURCE:
                args, twin_args = state["Arguments"], twin["Arguments"]
                assert twin_args["SystemPrompt"] != args["SystemPrompt"]
                twin_args["SystemPrompt"] = args["SystemPrompt"]
                if args.get("AllowedTools") == sm._ALLOWED_EXPR:
                    assert isinstance(twin_args["AllowedTools"], list) and twin_args["AllowedTools"]
                    twin_args["AllowedTools"] = sm._ALLOWED_EXPR
        assert restored == original, name


def test_renamed_transitions(asl):
    st = asl["States"]
    order = ["AppHealthCheck", "AppSummarize", "AppContext", "AppHypInput", "AppHypothesize", "AppParseHyp", "AppCheckHyp"]
    for here, there in zip(order, order[1:]):
        assert st[here]["Next"] == there
    assert st["AppCheckHyp"]["Choices"][0]["Next"] == "AppVerifyHypotheses" and st["AppCheckHyp"]["Default"] == "AppRepairHyp"
    assert st["AppCheckHyp2"]["Choices"][0]["Next"] == "AppVerifyHypotheses" and st["AppCheckHyp2"]["Default"] == "Report"
    assert st["AppContext"]["Catch"][0]["Next"] == "AppHypInput"
    assert st["AppVerifyHypotheses"]["Next"] == "AppReverifyCheck"
    assert st["AppRouteReverify"]["Choices"][0]["Next"] == "AppReverify" and st["AppRouteReverify"]["Default"] == "AppJudgeInput"
    assert st["AppReverifyMerge"]["Next"] == "AppJudgeInput" and st["AppJudgeInput"]["Next"] == "AppJudge"
    assert [c["Next"] for c in st["AppJudge"]["Catch"]] == ["AppRepair", "FailReport"]
    assert st["AppJudge"]["Next"] == "AppParse" and st["AppParse"]["Next"] == "AppCheckParse"
    # 판정이 유효하면 조치 계획 없이 바로 리포트
    assert st["AppCheckParse"] == {"Type": "Choice", "Choices": [{"Condition": "{% $parsed.valid %}", "Next": "Report"}],
                                   "Default": "AppRepair"}
    assert st["AppCheckParse2"] == {"Type": "Choice", "Choices": [{"Condition": "{% $parsed.valid %}", "Next": "Report"}],
                                    "Default": "Report"}
    assert st["AppRepair"]["Next"] == "AppParse2" and st["AppRepair"]["Catch"][0]["Next"] == "Report"
    proc = st["AppVerifyHypotheses"]["ItemProcessor"]
    assert proc["StartAt"] == "AppVerifyOne" and list(proc["States"]) == ["App" + n for n in INNER[1:]]
    assert proc["States"]["AppVerifyOne"]["Next"] == "AppVerifyValid"
    assert proc["States"]["AppVerifyOne"]["Catch"][0]["Next"] == "AppVerifyFailed"
    assert proc["States"]["AppVerifyRoute"]["Choices"][0]["Next"] == "AppVerifyDone"
    assert proc["States"]["AppVerifyRoute"]["Default"] == "AppVerifyRepair"
    assert st["AppHealthCheck"]["ItemProcessor"]["StartAt"] == "AppRunCheck"
    assert list(st["AppHealthCheck"]["ItemProcessor"]["States"]) == ["AppRunCheck"]


def test_seven_harness_tasks_carry_application_prompts_and_phase_tools(base, asl):
    flat, flat_base = _flat(asl["States"]), _flat(base["States"])
    tasks = {n: s for n, s in flat.items() if n.startswith("App") and s.get("Resource") == HARNESS_RESOURCE}
    assert set(tasks) == set(HARNESS)
    for name, (prompt, tools) in HARNESS.items():
        args, db_args = tasks[name]["Arguments"], flat_base[name[3:]]["Arguments"]
        assert args["SystemPrompt"] == [{"Text": A[prompt]}], name
        assert db_args["SystemPrompt"] == [{"Text": P[prompt]}], name
        if tools is None:
            assert args["Tools"] == [] and args["AllowedTools"] == [], name
        else:
            assert args["AllowedTools"] == tools and "Tools" not in args, name
        # 세션 ID·메시지·반복 수·시간 제한은 DB 상태와 같다 (hook 의 세션 규칙과 도구 예산이 그대로 적용됨)
        for key in ("HarnessArn", "RuntimeSessionId", "Messages", "MaxIterations", "TimeoutSeconds"):
            assert args[key] == db_args[key], (name, key)
        for key in ("TimeoutSeconds", "Retry", "Output"):
            assert tasks[name].get(key) == flat_base[name[3:]].get(key), (name, key)


def test_application_tool_lists_are_literal_appsignals_names():
    exposed = {"@dbops/appsignals___" + t for t in kit.APPSIGNALS_TOOLS}
    assert len(exposed) == 12
    for tools in (sm.APP_HYPOTHESIZE_TOOLS, sm.APP_VERIFY_TOOLS):
        assert set(tools) <= exposed and len(set(tools)) == len(tools)
        assert all(len(t) < 64 and not set(t) & set("*?[]") for t in tools)       # 글롭 없이 이름 그대로
    assert not any("audit" in t for t in sm.APP_VERIFY_TOOLS)                     # audit_* 는 워크플로 세션에 열지 않는다
    assert set(sm.APP_PHASE_TOOLS) == {n for n, (_, tools) in HARNESS.items() if tools is not None}
    assert sm.APP_ENGINE not in sm.ALLOWED_TOOLS


def test_no_app_state_gets_db_tools_and_no_db_state_gets_app_tools(base, asl):
    packed = json.dumps(sm._ALLOWED_EXPR)[1:-1]
    for name, state in asl["States"].items():
        text = json.dumps(state, ensure_ascii=False)
        if name.startswith("App"):
            assert packed not in text and "diag___" not in text and "'@dbops'" not in text, name
        elif name != "RouteIntake":
            assert "appsignals" not in text and "application" not in text, name
    db_harness = {n: s for n, s in _flat(asl["States"]).items()
                  if not n.startswith("App") and s.get("Resource") == HARNESS_RESOURCE}
    assert len(db_harness) == 10         # Planner 에게 다시 묻는 PlanRepair 포함
    for name, state in db_harness.items():
        assert state["Arguments"] == _flat(base["States"])[name]["Arguments"], name


# ── 라우팅 ──
def test_route_intake_gets_exactly_one_rule_in_front(base, asl):
    old, new = base["States"]["RouteIntake"]["Choices"], asl["States"]["RouteIntake"]["Choices"]
    assert new[0] == {"Condition": sm.APP_ROUTE_CONDITION, "Next": "AppHealthCheck", "Assign": old[0]["Assign"]}
    assert new[0]["Assign"] is not new[1]["Assign"]
    assert set(new[0]["Assign"]) == {"incident_id", "target", "symptom", "window", "language", "hc_ctx", "harness_outputs"}
    assert new[1:] == old and new[1]["Next"] == "HealthCheck"
    assert [n for n, s in asl["States"].items() if "AppHealthCheck" in _transitions(s)] == ["RouteIntake"]


# ── 그래프 ──
def test_branch_cannot_reach_plan_approval_or_execution(asl):
    st = asl["States"]
    reach = _reach(st, "AppHealthCheck")
    assert not reach & FORBIDDEN and "RouteVerdict" not in reach
    assert {n for n in reach if not n.startswith("App")} == {"Report", "FailReport", "Failed"}
    assert {n for n in reach if n.startswith("App")} == {"App" + n for n in CLONED + INNER}
    # Execute 로 가는 길은 여전히 승인 결과 하나뿐
    assert [n for n, s in st.items() if "Execute" in _transitions(s)] == ["RouteApproval"]
    assert [n for n, s in st.items() if "Plan" in _transitions(s)] == ["RouteVerdict"]
    # 승인 대기로 가는 길은 게이트 결과 둘뿐이고, 다시 묻는 길은 첫 게이트에서만 나온다
    assert sorted(n for n, s in st.items() if "WaitApproval" in _transitions(s)) == ["RouteGate", "RouteGate2"]
    assert [n for n, s in st.items() if "PlanRepair" in _transitions(s)] == ["RouteGate"]


def test_db_path_never_enters_the_branch(asl):
    st = asl["States"]
    reach = _reach(st, "HealthCheck")
    assert not any(n.startswith("App") for n in reach)
    for name, state in st.items():
        if not name.startswith("App") and name != "RouteIntake":
            assert not any(t.startswith("App") for t in _transitions(state)), name


def test_branch_uses_only_investigation_steps_never_mitigation(asl):
    steps = {}
    for name, state in _flat(asl["States"]).items():
        payload = (state.get("Arguments") or {}).get("Payload")
        if name.startswith("App") and isinstance(payload, dict) and "step" in payload:
            steps[name] = payload["step"]
    assert set(steps.values()) == {"hc_check", "hc_summarize", "context", "hypothesize_input", "parse_hypotheses",
                                   "verify_valid", "reverify_check", "reverify_merge", "judge_input", "parse"}
    assert not set(steps.values()) & MITIGATION_STEPS
    for name, step in steps.items():
        assert handler.STEPS[step].__module__ != "mitigation", name
    # 분기 안의 Task 는 단계 Lambda 와 Harness 뿐이다 (Executor 호출, 승인 토큰 대기 없음)
    resources = {s["Resource"] for n, s in _flat(asl["States"]).items() if n.startswith("App") and s["Type"] == "Task"}
    assert resources == {"arn:aws:states:::lambda:invoke", HARNESS_RESOURCE}
    assert sm.EXECUTOR not in json.dumps({n: s for n, s in asl["States"].items() if n.startswith("App")})


# ── 결과물 ──
def test_build_with_app_is_deterministic_and_serialisable():
    one, two = sm.build_with_app(P, A), sm.build_with_app(P, A)
    assert json.dumps(one, ensure_ascii=False, indent=1) == json.dumps(two, ensure_ascii=False, indent=1)


def test_write_with_app_reads_application_prompt_files(tmp_path):
    prompts_dir = kit.make_prompts_dir(tmp_path / "prompts", with_app=True)
    out = tmp_path / "asl.json"
    sm.write(out, prompts_dir, app_enabled=True)
    assert out.read_text(encoding="utf-8") == json.dumps(sm.build_with_app(P, A), ensure_ascii=False, indent=1)
    assert json.loads(out.read_text(encoding="utf-8"))["States"]["AppJudge"]["Arguments"]["SystemPrompt"][0]["Text"] == A["judge"]


def test_write_with_app_fails_without_application_prompts(tmp_path):
    prompts_dir = kit.make_prompts_dir(tmp_path / "prompts", with_app=False)
    with pytest.raises(FileNotFoundError):
        sm.write(tmp_path / "asl.json", prompts_dir, app_enabled=True)
    assert not (tmp_path / "asl.json").exists()


# ── 전제가 깨지면 빌드 실패 ──
def test_attach_twice_is_refused():
    asl = sm.build_with_app(P, A)
    with pytest.raises(ValueError, match="겹칩니다"):
        sm._attach_app_branch(asl, P, A)


def test_existing_name_collision_is_refused():
    asl = sm.build(P)
    asl["States"]["AppVerifyOne"] = {"Type": "Succeed"}       # Map 내부에 생길 이름과 겹침
    with pytest.raises(ValueError, match="AppVerifyOne"):
        sm._attach_app_branch(asl, P, A)


def test_missing_state_to_clone_is_refused():
    asl = sm.build(P)
    del asl["States"]["ReverifyMerge"]
    with pytest.raises(ValueError, match="ReverifyMerge"):
        sm._attach_app_branch(asl, P, A)


def test_cloned_harness_state_with_unknown_prompt_is_refused(monkeypatch):
    monkeypatch.setattr(sm, "APP_CLONED", sm.APP_CLONED + ("Plan",))      # Plan 은 planner 프롬프트 → 대응 없음
    with pytest.raises(ValueError, match="AppPlan"):
        sm.build_with_app(P, A)


def test_ambiguous_prompt_mapping_is_refused():
    same = {**P, "verify": P["hypothesize"]}
    with pytest.raises(ValueError, match="정확히 대응"):
        sm.build_with_app(same, A)


def test_tool_phase_without_tool_list_is_refused(monkeypatch):
    monkeypatch.setattr(sm, "APP_PHASE_TOOLS", {k: v for k, v in sm.APP_PHASE_TOOLS.items() if k != "AppReverify"})
    with pytest.raises(ValueError, match="AppReverify"):
        sm.build_with_app(P, A)


def test_reaching_plan_is_refused(monkeypatch):
    monkeypatch.setattr(sm, "_APP_REDIRECT", {})         # RouteVerdict → Plan 으로 새는 경우
    with pytest.raises(ValueError, match="조치·승인·실행"):
        sm.build_with_app(P, A)


def test_leaving_the_branch_elsewhere_is_refused(monkeypatch):
    monkeypatch.setattr(sm, "_APP_REDIRECT", {"RouteVerdict": "Merged"})
    with pytest.raises(ValueError, match="Merged"):
        sm.build_with_app(P, A)


def test_leftover_db_tool_expression_is_refused():
    asl = sm.build_with_app(P, A)
    asl["States"]["AppHypothesize"]["Arguments"]["AllowedTools"] = sm._ALLOWED_EXPR
    with pytest.raises(ValueError, match="AppHypothesize"):
        sm._check_app_branch(asl["States"])


def test_route_rule_requires_the_single_started_rule():
    asl = sm.build(P)
    asl["States"]["RouteIntake"]["Choices"][0]["Next"] = "Summarize"
    with pytest.raises(ValueError, match="RouteIntake"):
        sm._attach_app_branch(asl, P, A)
