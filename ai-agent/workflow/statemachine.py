"""
인시던트 상태 머신 정의(ASL, JSONata) 생성.

Intake → Health Check(Map) → Context(토폴로지·최근 변경·알람·과거 조사, LLM 없음)
  → Hypothesize(Harness, 기본 2개·최대 4개 + 반증 계획) → VerifyHypotheses(Map, 가설마다 별도 Harness 세션이 동시에 지지·반증 조회)
  → JudgeInput(반증 없는 supported 를 결정론으로 강등) → Judge(Harness, 도구 없음, 원인·기여·증상 판정) → 출력 검증(1회 재요청)
  → [root cause 있음] Plan(Harness, Planner, 도구 없음) → 정책 게이트 → 승인 대기(waitForTaskToken)
  → Execute(승인된 단계만, 순차, 재시도 없음) → 60초 대기 → 재점검 → Verify → Report
무승인 실행 경로는 없다 (FR-GATE-01): Execute 로 가는 길은 승인 결과(approved)를 거치는 것 하나뿐이다.
애플리케이션 서비스 대상(engine=application)은 RouteIntake 에서 별도 분기(App* 상태)로 간다. 분기는 빌드 때
APP_SIGNALS_ENVIRONMENT 가 있을 때만 붙고(build_with_app), 없으면 build() 결과 그대로다 (파일 끝 참고).

치환자: ${StepsFunctionArn}, ${HarnessArn}, ${ExecutorFunctionArn} (CloudFormation DefinitionSubstitutions)
"""

import copy
import json
from pathlib import Path

STEPS = "${StepsFunctionArn}"
HARNESS = "${HarnessArn}"
EXECUTOR = "${ExecutorFunctionArn}"
APPROVAL_WAIT_SECONDS = 3600   # 승인 레코드 TTL 과 같게 (FR-APR-02/05)
REPAIR_TRUNCATED = ("직전 응답이 출력 길이 한도로 끊겼습니다. 도구를 다시 호출하지 말고, 지금까지의 조사 결론을 출력 계약 JSON "
                    "하나로 다시 출력하세요. 가설당 증거 3개 이하, 문자열 300자 이하, 가설 8개 이하로 줄이세요.")


def _lambda(step: str, payload: dict, **extra) -> dict:
    """단계 Lambda 호출 Task (JSONata). payload 값은 JSONata 식 문자열."""
    state = {
        "Type": "Task",
        "Resource": "arn:aws:states:::lambda:invoke",
        "Arguments": {"FunctionName": STEPS, "Payload": {"step": step, **payload}},
        "Output": "{% $states.result.Payload %}",
        # Lambda 서비스 일시 오류만 재시도 (단계 로직 오류는 재시도하지 않음)
        "Retry": [{"ErrorEquals": ["Lambda.ServiceException", "Lambda.TooManyRequestsException",
                                   "Lambda.SdkClientException"],
                   "IntervalSeconds": 2, "MaxAttempts": 3, "BackoffRate": 2}],
    }
    state.update(extra)
    return state


_CATCH_TO_FAIL = [{"ErrorEquals": ["States.ALL"], "Next": "FailReport",
                   "Assign": {"error": "{% $states.errorOutput %}"}}]


# 단계별 토큰 합계만 남긴다 (Harness 출력 전체를 변수에 쌓으면 상태 크기 한도 256KB 에 가까워짐)
# Step Functions 가 실행 시점에 콜백 핸들을 넣는 JSONata 식 (리터럴 자격 증명이 아니다)
_TASK_CALLBACK_EXPR = "{% $states.context.Task.Token %}"
_KEEP_USAGE = "{% $append($harness_outputs, [{'Usage': $states.result.Usage}]) %}"
_THROTTLE_RETRY = [{"ErrorEquals": ["BedrockAgentCore.ThrottlingException"],
                    "IntervalSeconds": 10, "MaxAttempts": 2, "BackoffRate": 2}]


# 엔진별로 쓸 도구만 모델에 보낸다. 도구 정의는 모델 요청마다 입력 토큰으로 다시 들어가므로
# 52개 전체 대신 이 엔진의 도구(+ 공통)만 열면 가설·검증 세션 토큰이 크게 준다.
# 패턴은 Harness allowedTools 의 @server/glob 형식 (도구 이름 = Gateway 대상 diag + "___" + 도구)
_COMMON_TOOLS = ["get_database_insight_metrics", "get_top_sql", "get_wait_events", "get_os_metrics",
                 "capture_baseline", "query_prometheus", "get_prometheus_engine_metrics", "analyze_log_error_trend"]
ENGINE_TOOLS = {
    # get_window_top_sql: 조사 구간 증가분 Top SQL (AMP exporter 누적 counter 의 increase). PG·MySQL 만 지원
    "postgresql": ["get_pg_*", "explain_pg_query", "get_postgresql_*", "get_window_top_sql"],
    "mysql": ["*mysql*", "get_window_top_sql"],
    "sqlserver": ["*sqlserver*"],
    "valkey": ["*elasticache*"],
}
ALLOWED_TOOLS = {engine: [f"@dbops/diag___{t}" for t in _COMMON_TOOLS + pats] for engine, pats in ENGINE_TOOLS.items()}
# 엔진을 모르면(정상 경로에서는 없음) 전체를 연다
_ALLOWED_EXPR = "{% $exists($lookup(" + json.dumps(ALLOWED_TOOLS) + ", $target.engine)) ? $lookup(" \
                + json.dumps(ALLOWED_TOOLS) + ", $target.engine) : ['@dbops'] %}"


def _harness(prompt: str, session: str, message: str, tools: bool, iterations: int, timeout: int, **extra) -> dict:
    state = {
        "Type": "Task",
        "Resource": "arn:aws:states:::bedrockagentcore:invokeHarness",
        "Arguments": {
            "HarnessArn": HARNESS,
            "RuntimeSessionId": session,
            "SystemPrompt": [{"Text": prompt}],
            **({"AllowedTools": _ALLOWED_EXPR} if tools else {"Tools": [], "AllowedTools": []}),
            "Messages": [{"Role": "user", "Content": [{"Text": message}]}],
            "MaxIterations": iterations,
            "TimeoutSeconds": timeout,
        },
        "TimeoutSeconds": timeout + 60,
        "Retry": _THROTTLE_RETRY,
    }
    state.update(extra)
    return state


def build(prompts: dict) -> dict:
    planner_prompt = prompts["planner"]
    return {
        "Comment": "AI DBOps incident workflow (diagnosis, plan, human approval, execution, verification)",
        "QueryLanguage": "JSONata",
        "StartAt": "Intake",
        "States": {
            "Intake": _lambda("intake", {
                "target_id": "{% $exists($states.input.target_id) ? $states.input.target_id : '' %}",
                "symptom": "{% $exists($states.input.symptom) ? $states.input.symptom : '' %}",
                "server_id": "{% $exists($states.input.server_id) ? $states.input.server_id : '' %}",
                "source": "{% $exists($states.input.source) ? $states.input.source : 'manual' %}",
                "requested_by": "{% $exists($states.input.requested_by) ? $states.input.requested_by : '' %}",
                "execution_arn": "{% $states.context.Execution.Id %}",
                "lab": "{% $exists($states.input.lab) ? $states.input.lab : null %}",
                # T1 진입점 (FR-IN-03) / CloudWatch 알람 (FR-IN-02, EventBridge 가 detail 을 alarm 으로 전달)
                "db_identifier": "{% $exists($states.input.db_identifier) ? $states.input.db_identifier : '' %}",
                "mode": "{% $exists($states.input.mode) ? $states.input.mode : '' %}",
                "collection_interval": "{% $exists($states.input.collection_interval) ? $states.input.collection_interval : '' %}",
                "alarm": "{% $exists($states.input.alarm) ? $states.input.alarm : null %}",
                # 증상이 보인 시각 (선택). 조사 시간창의 기준 (window.py)
                "incident_time": "{% $exists($states.input.incident_time) ? $states.input.incident_time : '' %}",
                # 조사 결과를 쓰는 언어 (ko | en, 선택). 없으면 Intake 가 배포 기본값을 쓴다
                "language": "{% $exists($states.input.language) ? $states.input.language : '' %}",
            }, Next="RouteIntake"),
            "RouteIntake": {
                "Type": "Choice",
                "Choices": [
                    {"Condition": "{% $states.input.outcome = 'STARTED' %}", "Next": "HealthCheck",
                     "Assign": {"incident_id": "{% $states.input.incident_id %}",
                                "target": "{% $states.input.target %}",
                                "symptom": "{% $states.input.symptom %}",
                                "window": "{% $states.input.window %}",
                                "language": "{% $states.input.language %}",
                                "hc_ctx": "{% $states.input.checks[0].ctx %}",
                                "harness_outputs": "{% [] %}"}},
                    {"Condition": "{% $states.input.outcome = 'MERGED' %}", "Next": "Merged"},
                ],
                "Default": "Rejected",
            },
            "Merged": {"Type": "Succeed", "Comment": "진행 중인 인시던트에 신호를 병합 (FR-IN-05)"},
            "Rejected": {"Type": "Fail", "Error": "{% $states.input.error_code %}",
                         "Cause": "{% $states.input.message %}"},
            # ── Health Check: LLM 없이 엔진별 고정 점검 병렬 실행 (FR-HC-01) ──
            "HealthCheck": {
                "Type": "Map",
                "Items": "{% $states.input.checks %}",
                "MaxConcurrency": 8,
                "ItemProcessor": {
                    "ProcessorConfig": {"Mode": "INLINE"},
                    "StartAt": "RunCheck",
                    "States": {"RunCheck": _lambda("hc_check", {
                        "incident_id": "{% $states.input.incident_id %}",
                        "check_id": "{% $states.input.check_id %}",
                        "ctx": "{% $states.input.ctx %}",
                    }, End=True)},
                },
                "Catch": _CATCH_TO_FAIL,
                "Next": "Summarize",
            },
            "Summarize": _lambda("hc_summarize", {
                "incident_id": "{% $incident_id %}", "target": "{% $target %}", "symptom": "{% $symptom %}",
                "window": "{% $window %}", "language": "{% $language %}", "results": "{% $states.input %}",
            }, Catch=_CATCH_TO_FAIL, Assign={"base_message": "{% $states.result.Payload.investigator_message %}"},
               Next="Context"),
            # ── 컨텍스트: 무엇이 영향을 받았고 최근 무엇이 바뀌었나 (LLM 없음). 실패해도 조사는 계속 ──
            "Context": _lambda("context", {"incident_id": "{% $incident_id %}", "target": "{% $target %}"},
                               Catch=[{"ErrorEquals": ["States.ALL"], "Next": "HypInput",
                                       "Assign": {"ctx": {"gaps": [{"area": "context", "reason": "{% $string($states.errorOutput) %}"}]}}}],
                               Assign={"ctx": "{% $states.result.Payload.context %}"}, Next="HypInput"),
            "HypInput": _lambda("hypothesize_input", {
                "investigator_message": "{% $base_message %}", "context": "{% $ctx %}",
            }, Catch=_CATCH_TO_FAIL, Next="Hypothesize"),
            # ── 가설 생성: 서로 다른 관점의 경쟁 가설 + 가설마다 반증 계획 ──
            "Hypothesize": _harness(prompts["hypothesize"], "{% $incident_id & '-hypothesize' %}",
                                    "{% $states.input.message %}", tools=True, iterations=6, timeout=300,
                                    Catch=_CATCH_TO_FAIL, Assign={"harness_outputs": _KEEP_USAGE},
                                    Output="{% $states.result %}", Next="ParseHyp"),
            "ParseHyp": _lambda("parse_hypotheses", {
                "incident_id": "{% $incident_id %}", "attempt": 1, "harness_output": "{% $states.input %}",
                "investigator_message": "{% $base_message %}", "context": "{% $ctx %}",
            }, Catch=_CATCH_TO_FAIL, Assign={"hyp": "{% $states.result.Payload %}"}, Next="CheckHyp"),
            "CheckHyp": {"Type": "Choice", "Choices": [{"Condition": "{% $hyp.valid %}", "Next": "VerifyHypotheses"}],
                         "Default": "RepairHyp"},
            "RepairHyp": _harness(prompts["hypothesize"], "{% $incident_id & '-hypothesize' %}",
                                  "{% $hyp.repair_message %}", tools=False, iterations=2, timeout=240,
                                  Catch=_CATCH_TO_FAIL, Assign={"harness_outputs": _KEEP_USAGE},
                                  Output="{% $states.result %}", Next="ParseHyp2"),
            "ParseHyp2": _lambda("parse_hypotheses", {
                "incident_id": "{% $incident_id %}", "attempt": 2, "harness_output": "{% $states.input %}",
                "investigator_message": "{% $base_message %}", "context": "{% $ctx %}",
            }, Catch=_CATCH_TO_FAIL, Assign={"hyp": "{% $states.result.Payload %}"}, Next="CheckHyp2"),
            "CheckHyp2": {"Type": "Choice", "Choices": [{"Condition": "{% $hyp.valid %}", "Next": "VerifyHypotheses"}],
                          "Default": "Report",
                          "Assign": {"parsed": {"valid": False, "errors": "{% $hyp.errors %}"}}},
            # ── 병렬 검증: 가설마다 별도 Harness 세션 (도구 예산 6, 반증 조회 필수). 하나가 실패해도 나머지는 계속 ──
            "VerifyHypotheses": {
                "Type": "Map",
                "Items": "{% $hyp.items %}",
                "MaxConcurrency": 4,
                "ItemProcessor": {
                    "ProcessorConfig": {"Mode": "INLINE"},
                    "StartAt": "VerifyOne",
                    "States": {
                        "VerifyOne": _harness(prompts["verify"], "{% $states.input.session_id %}",
                                              "{% $states.input.message %}", tools=True, iterations=6, timeout=300,
                                              Output="{% {'id': $states.input.id, 'session_id': $states.input.session_id, "
                                                     "'output': $states.result} %}",
                                              Catch=[{"ErrorEquals": ["States.ALL"], "Next": "VerifyFailed",
                                                      "Assign": {"verify_error": "{% $states.errorOutput %}"}}],
                                              Next="VerifyValid"),
                        # 출력 계약 위반이면 같은 검증 세션에 1회 재요청 (조회한 근거를 버리지 않도록)
                        "VerifyValid": _lambda("verify_valid", {
                            "id": "{% $states.input.id %}", "session_id": "{% $states.input.session_id %}",
                            "output": "{% $states.input.output %}",
                        }, Catch=[{"ErrorEquals": ["States.ALL"], "Next": "VerifyFailed",
                                   "Assign": {"verify_error": "{% $states.errorOutput %}"}}],
                           Next="VerifyRoute"),
                        "VerifyRoute": {"Type": "Choice",
                                        "Choices": [{"Condition": "{% $states.input.valid %}", "Next": "VerifyDone"}],
                                        "Default": "VerifyRepair"},
                        "VerifyDone": {"Type": "Pass",
                                       "Output": {"id": "{% $states.input.id %}", "output": "{% $states.input.output %}"},
                                       "End": True},
                        "VerifyRepair": _harness(prompts["verify"], "{% $states.input.session_id %}",
                                                 "{% $states.input.repair_message %}", tools=False, iterations=2,
                                                 timeout=240,
                                                 Output="{% {'id': $states.input.id, 'output': $states.result} %}",
                                                 Catch=[{"ErrorEquals": ["States.ALL"], "Next": "VerifyFailed",
                                                         "Assign": {"verify_error": "{% $states.errorOutput %}"}}],
                                                 End=True),
                        "VerifyFailed": {"Type": "Pass",
                                         "Output": {"id": "{% $states.input.id %}", "error": "{% $string($verify_error) %}"},
                                         "End": True},
                    },
                },
                "Catch": _CATCH_TO_FAIL,
                "Assign": {"harness_outputs": "{% $append($harness_outputs, $states.result[$exists(output)].{'Usage': output.Usage}) %}",
                           "verify_results": "{% $states.result %}"},
                "Next": "ReverifyCheck",
            },
            # ── ABNORMAL 이 있는데 모든 가설이 반증되면 지지 근거가 가장 많은 가설 하나만 1회 재검증 (그 밖에는 그대로 통과) ──
            "ReverifyCheck": _lambda("reverify_check", {
                "incident_id": "{% $incident_id %}", "results": "{% $verify_results %}",
                "hypotheses": "{% $hyp.hypotheses %}", "investigator_message": "{% $base_message %}",
            }, Catch=[{"ErrorEquals": ["States.ALL"], "Next": "JudgeInput"}],
               Assign={"rv": "{% $states.result.Payload %}"}, Next="RouteReverify"),
            "RouteReverify": {"Type": "Choice",
                              "Choices": [{"Condition": "{% $rv.reverify = true %}", "Next": "Reverify"}],
                              "Default": "JudgeInput"},
            "Reverify": _harness(prompts["verify"], "{% $rv.session_id %}", "{% $rv.message %}",
                                 tools=True, iterations=6, timeout=360,
                                 Catch=[{"ErrorEquals": ["States.ALL"], "Next": "ReverifyMerge"}],
                                 Assign={"harness_outputs": _KEEP_USAGE}, Output="{% $states.result %}",
                                 Next="ReverifyMerge"),
            "ReverifyMerge": _lambda("reverify_merge", {
                "results": "{% $verify_results %}", "id": "{% $rv.id %}", "output": "{% $states.input %}",
            }, Catch=[{"ErrorEquals": ["States.ALL"], "Next": "JudgeInput"}],
               Assign={"verify_results": "{% $states.result.Payload.results %}"}, Next="JudgeInput"),
            # 반증 단계를 워크플로로 강제: 반증 조회 없는 supported 는 여기서 inconclusive 로 내려간다
            "JudgeInput": _lambda("judge_input", {
                "incident_id": "{% $incident_id %}", "results": "{% $verify_results %}", "hypotheses": "{% $hyp.hypotheses %}",
                "investigator_message": "{% $base_message %}", "context": "{% $ctx %}",
            }, Catch=_CATCH_TO_FAIL, Next="Judge"),
            "Judge": _harness(prompts["judge"], "{% $incident_id & '-judge' %}", "{% $states.input.message %}",
                              tools=False, iterations=2, timeout=480,
                              Catch=[{"ErrorEquals": ["BedrockAgentCore.RuntimeClientErrorException"], "Next": "Repair",
                                      "Assign": {"parsed": {"valid": False, "errors": ["{% $states.errorOutput.Cause %}"],
                                                            "repair_message": REPAIR_TRUNCATED}}}] + _CATCH_TO_FAIL,
                              Assign={"harness_outputs": _KEEP_USAGE}, Output="{% $states.result %}", Next="Parse"),
            "Parse": _lambda("parse", {
                "incident_id": "{% $incident_id %}", "engine": "{% $target.engine %}", "attempt": 1,
                "harness_output": "{% $states.input %}",
            }, Catch=_CATCH_TO_FAIL, Assign={"parsed": "{% $states.result.Payload %}"}, Next="CheckParse"),
            "CheckParse": {
                "Type": "Choice",
                "Choices": [{"Condition": "{% $parsed.valid %}", "Next": "RouteVerdict"}],
                "Default": "Repair",
            },
            # ── 출력 계약·검증 일관성 위반 시 같은 판정 세션에 1회 재요청 (FR-INV-05) ──
            "Repair": _harness(prompts["judge"], "{% $incident_id & '-judge' %}", "{% $parsed.repair_message %}",
                               tools=False, iterations=2, timeout=300,
                               Catch=[{"ErrorEquals": ["States.ALL"], "Next": "Report"}],
                               Assign={"harness_outputs": _KEEP_USAGE}, Output="{% $states.result %}", Next="Parse2"),
            "Parse2": _lambda("parse", {
                "incident_id": "{% $incident_id %}", "engine": "{% $target.engine %}", "attempt": 2,
                "harness_output": "{% $states.input %}",
            }, Catch=_CATCH_TO_FAIL, Assign={"parsed": "{% $states.result.Payload %}"}, Next="CheckParse2"),
            "CheckParse2": {
                "Type": "Choice",
                "Choices": [{"Condition": "{% $parsed.valid %}", "Next": "RouteVerdict"}],
                "Default": "Report",
            },
            # ── S2: root cause 가 있으면 조치 계획 ──
            "RouteVerdict": {
                "Type": "Choice",
                "Choices": [{"Condition": "{% $parsed.verdict = 'root_cause_found' and $exists($parsed.planner_message) %}",
                             "Next": "Plan"}],
                "Default": "Report",
            },
            # Planner: 같은 Harness 를 다른 system prompt 로, 도구 없이 호출 (FR-PLAN-01)
            "Plan": _harness(planner_prompt, "{% $incident_id & '-plan' %}", "{% $parsed.planner_message %}",
                             tools=False, iterations=2, timeout=300,
                             Catch=[{"ErrorEquals": ["States.ALL"], "Next": "Report"}],
                             Assign={"harness_outputs": _KEEP_USAGE, "plan_output": "{% $states.result %}",
                                     "first_plan_output": "{% $states.result %}"},
                             Output="{% $states.result %}", Next="Gate"),
            "Gate": _lambda("gate", {
                "incident_id": "{% $incident_id %}", "target": "{% $target %}", "harness_output": "{% $states.input %}",
                "attempt": 1,
            }, Catch=_CATCH_TO_FAIL, Assign={"gate": "{% $states.result.Payload %}"}, Next="RouteGate"),
            "RouteGate": {
                "Type": "Choice",
                "Choices": [{"Condition": "{% $exists($gate.repair_message) %}", "Next": "PlanRepair"},
                            {"Condition": "{% $count($gate.executable_steps) > 0 %}", "Next": "WaitApproval"}],
                "Default": "Report",
            },
            # ── 실행 단계에 필수 설명이 빠졌으면 같은 Planner 세션에 한 번 다시 묻는다. 다시 묻는 호출이 실패하거나
            #    돌아온 답을 계획으로 쓸 수 없으면 처음 계획을 그대로 분류한다 (빠진 단계는 사람 검토로 남는다):
            #    둘째 게이트는 다시 받은 답과 처음 계획을 함께 받는다 ──
            "PlanRepair": _harness(planner_prompt, "{% $incident_id & '-plan' %}", "{% $gate.repair_message %}",
                                   tools=False, iterations=2, timeout=300,
                                   Catch=[{"ErrorEquals": ["States.ALL"], "Next": "Gate2"}],
                                   Assign={"harness_outputs": _KEEP_USAGE, "plan_output": "{% $states.result %}"},
                                   Output="{% $states.result %}", Next="Gate2"),
            "Gate2": _lambda("gate", {
                "incident_id": "{% $incident_id %}", "target": "{% $target %}", "harness_output": "{% $plan_output %}",
                "fallback_output": "{% $first_plan_output %}", "attempt": 2,
            }, Catch=_CATCH_TO_FAIL, Assign={"gate": "{% $states.result.Payload %}"}, Next="RouteGate2"),
            "RouteGate2": {
                "Type": "Choice",
                "Choices": [{"Condition": "{% $count($gate.executable_steps) > 0 %}", "Next": "WaitApproval"}],
                "Default": "Report",
            },
            # ── 승인 대기: Harness 세션을 유지하지 않는다 (FR-APR-01). 토큰은 승인 Lambda 만 사용 ──
            "WaitApproval": {
                "Type": "Task",
                "Resource": "arn:aws:states:::lambda:invoke.waitForTaskToken",
                "Arguments": {"FunctionName": STEPS, "Payload": {
                    "step": "register_approval", "incident_id": "{% $incident_id %}",
                    "task_token": _TASK_CALLBACK_EXPR,
                    "steps": "{% $gate.executable_steps %}", "expires_at": "{% $gate.approval_expires_at %}"}},
                "TimeoutSeconds": APPROVAL_WAIT_SECONDS,
                "Catch": [{"ErrorEquals": ["States.Timeout"], "Next": "ExpireApproval"},
                          {"ErrorEquals": ["States.ALL"], "Next": "FailReport",
                           "Assign": {"error": "{% $states.errorOutput %}"}}],
                "Assign": {"approval": "{% $states.result %}"},
                "Next": "RouteApproval",
            },
            "ExpireApproval": _lambda("expire_approval", {
                "incident_id": "{% $incident_id %}", "steps": "{% $gate.executable_steps %}",
            }, Catch=_CATCH_TO_FAIL, Next="Report"),
            "RouteApproval": {
                "Type": "Choice",
                "Choices": [{"Condition": "{% $count($approval.approved) > 0 %}", "Next": "Execute"}],
                "Default": "Report",
            },
            # ── 실행: 승인된 단계만, 하나씩, 재시도 없음 (FR-EXE-09). 실패는 '결과 불명'으로 기록 ──
            "Execute": {
                "Type": "Map",
                "Items": "{% $approval.approved %}",
                "ItemSelector": {"incident_id": "{% $incident_id %}", "target": "{% $target %}",
                                 "step": "{% $states.context.Map.Item.Value %}"},
                "MaxConcurrency": 1,
                "ItemProcessor": {
                    "ProcessorConfig": {"Mode": "INLINE"},
                    "StartAt": "ExecuteStep",
                    "States": {
                        "ExecuteStep": {
                            "Type": "Task",
                            "Resource": "arn:aws:states:::lambda:invoke",
                            "Arguments": {"FunctionName": EXECUTOR, "Payload": "{% $states.input %}"},
                            "Output": "{% $states.result.Payload %}",
                            "TimeoutSeconds": 900,
                            "Catch": [{"ErrorEquals": ["States.ALL"], "Next": "UnknownResult",
                                       "Assign": {"exec_error": "{% $states.errorOutput %}"}}],
                            "End": True,
                        },
                        "UnknownResult": {
                            "Type": "Pass",
                            "Output": {"step_id": "{% $states.input.step.step_id %}",
                                       "action": "{% $states.input.step.action %}",
                                       "status": "UNKNOWN_RESULT", "reason": "{% $string($exec_error) %}"},
                            "End": True,
                        },
                    },
                },
                "Catch": _CATCH_TO_FAIL,
                "Assign": {"exec_results": "{% $states.result %}"},
                "Next": "ActionCheck",
            },
            # ── 조치 후 확인 1) 실행 전후 값으로 코드가 바로 판정 (재점검 대기 전에 화면에 표시). 실패해도 계속 ──
            "ActionCheck": _lambda("action_check", {
                "incident_id": "{% $incident_id %}", "exec_results": "{% $exec_results %}",
            }, Catch=[{"ErrorEquals": ["States.ALL"], "Next": "WaitVerify"}], Next="WaitVerify"),
            "WaitVerify": {"Type": "Wait", "Seconds": 60, "Next": "VerifyChecks"},
            # 처음 ABNORMAL 이던 점검만 다시 실행 (post_validate 의 기본 기준)
            "VerifyChecks": {
                "Type": "Map",
                "Items": "{% $gate.abnormal_check_ids %}",
                "ItemSelector": {"incident_id": "{% $incident_id %}", "check_id": "{% $states.context.Map.Item.Value %}",
                                 "ctx": "{% $hc_ctx %}", "phase": "verify"},
                "MaxConcurrency": 8,
                "ItemProcessor": {
                    "ProcessorConfig": {"Mode": "INLINE"},
                    "StartAt": "RecheckOne",
                    "States": {"RecheckOne": _lambda("hc_check", {
                        "incident_id": "{% $states.input.incident_id %}", "check_id": "{% $states.input.check_id %}",
                        "ctx": "{% $states.input.ctx %}", "phase": "verify"}, End=True)},
                },
                "Catch": _CATCH_TO_FAIL,
                "Assign": {"after_checks": "{% $states.result %}", "postcheck_output": None},
                "Next": "PostcheckInput",
            },
            # ── 조치 후 확인 2) 계획의 성공 기준(post_validate)을 에이전트가 읽기 전용 도구로 확인. 실패해도 판정은 계속 ──
            "PostcheckInput": _lambda("postcheck_input", {
                "incident_id": "{% $incident_id %}", "target": "{% $target %}", "language": "{% $language %}",
                "exec_results": "{% $exec_results %}", "approved": "{% $approval.approved %}",
            }, Catch=[{"ErrorEquals": ["States.ALL"], "Next": "Verify"}],
               Assign={"pc": "{% $states.result.Payload %}"}, Next="RoutePostcheck"),
            "RoutePostcheck": {"Type": "Choice",
                               "Choices": [{"Condition": "{% $pc.run = true %}", "Next": "Postcheck"}],
                               "Default": "Verify"},
            "Postcheck": _harness(prompts["postcheck"], "{% $pc.session_id %}", "{% $pc.message %}",
                                  tools=True, iterations=6, timeout=300,
                                  Catch=[{"ErrorEquals": ["States.ALL"], "Next": "Verify"}],
                                  Assign={"harness_outputs": _KEEP_USAGE, "postcheck_output": "{% $states.result %}"},
                                  Next="Verify"),
            "Verify": _lambda("verify", {
                "incident_id": "{% $incident_id %}", "exec_results": "{% $exec_results %}",
                "after_checks": "{% $after_checks %}", "postcheck_output": "{% $postcheck_output %}",
            }, Catch=_CATCH_TO_FAIL, Next="Report"),
            "Report": _lambda("report", {
                "incident_id": "{% $incident_id %}", "parsed": "{% $parsed %}",
                "harness_outputs": "{% $harness_outputs %}",
            }, Catch=_CATCH_TO_FAIL, End=True),
            # ── 실패: Escalate 리포트를 남기고 잠금 해제 후 실패로 끝냄 ──
            "FailReport": _lambda("fail", {
                "incident_id": "{% $incident_id %}", "error": "{% $error %}",
                "harness_outputs": "{% $harness_outputs %}",
            }, Next="Failed"),
            "Failed": {"Type": "Fail", "Error": "InvestigationFailed",
                       "Cause": "조사 단계가 실패했습니다. Journal 의 REPORT 항목을 확인하세요."},
        },
    }


# ───────────────────────────── 애플리케이션 서비스 분기 (App*) ─────────────────────────────
# engine=application 대상(svc-<service>)은 같은 상태 머신의 별도 분기로 조사한다.
#   AppHealthCheck → AppSummarize → AppContext → AppHypInput → AppHypothesize → AppVerifyHypotheses(Map)
#   → AppJudgeInput → AppJudge → AppParse → Report
# 분기는 build() 가 만든 DB 상태를 복제해서 만든다 (이름에 App 접두사, system prompt 와 도구 목록만 교체).
#   - 기존 상태는 RouteIntake.Choices 맨 앞에 규칙 하나를 넣는 것 말고는 바꾸지 않는다
#   - 조치 계획·승인·실행·조치 후 확인 상태는 복제하지 않는다: 판정이 끝나면 바로 Report (권고만, 실행 없음)
#   - 복제이므로 DB 상태를 고치면 다음 빌드에서 App* 사본에도 같은 변경이 들어간다
APP_ENGINE = "application"
_APP = "@dbops/appsignals___"
APP_HYPOTHESIZE_TOOLS = [_APP + t for t in ("find_traces", "get_endpoint_performance", "query_service_metrics")]
APP_VERIFY_TOOLS = APP_HYPOTHESIZE_TOOLS + [_APP + t for t in ("get_xray_trace", "list_change_events")]
APP_PHASE_TOOLS = {"AppHypothesize": APP_HYPOTHESIZE_TOOLS, "AppVerifyOne": APP_VERIFY_TOOLS, "AppReverify": APP_VERIFY_TOOLS}
APP_CLONED = ("HealthCheck", "Summarize", "Context", "HypInput", "Hypothesize", "ParseHyp", "CheckHyp", "RepairHyp",
              "ParseHyp2", "CheckHyp2", "VerifyHypotheses", "ReverifyCheck", "RouteReverify", "Reverify", "ReverifyMerge",
              "JudgeInput", "Judge", "Parse", "CheckParse", "Repair", "Parse2", "CheckParse2")
APP_FORBIDDEN = frozenset({"Plan", "Gate", "RouteGate", "PlanRepair", "Gate2", "RouteGate2",
                           "WaitApproval", "ExpireApproval", "RouteApproval", "Execute",
                           "ActionCheck", "WaitVerify", "VerifyChecks", "PostcheckInput", "RoutePostcheck", "Postcheck", "Verify"})
APP_ROUTE_CONDITION = ("{% $states.input.outcome = 'STARTED' and $exists($states.input.target.engine) "
                       "and $states.input.target.engine = 'application' %}")
APP_PROMPT_NAMES = ("hypothesize", "verify", "judge")
_APP_PREFIX = "App"
_APP_ENTRY = "AppHealthCheck"
_APP_SHARED = frozenset({"Report", "FailReport", "Failed"})     # 분기가 끝나는 공용 상태
_APP_REDIRECT = {"RouteVerdict": "Report"}                      # 판정 뒤 조치 계획으로 가지 않는다
_HARNESS_RESOURCE = "arn:aws:states:::bedrockagentcore:invokeHarness"


def _inner_states(state: dict) -> dict:
    """Map 상태 안의 상태들 (없으면 빈 dict)."""
    return (state.get("ItemProcessor") or {}).get("States") or {}


def _all_state_names(states: dict) -> list[str]:
    """최상위 + Map 내부 상태 이름 전부 (ASL 은 상태 머신 전체에서 이름이 겹치면 안 된다)."""
    names = []
    for name, state in states.items():
        names.append(name)
        names += _all_state_names(_inner_states(state))
    return names


def _targets(state: dict) -> list[str]:
    """한 상태에서 나가는 전이 대상 (Next, Default, Choices, Catch)."""
    out = [state.get("Next"), state.get("Default")]
    out += [rule.get("Next") for rule in state.get("Choices", []) + state.get("Catch", [])]
    return [t for t in out if t]


def _retarget(state: dict, rename: dict) -> dict:
    """복제한 상태의 전이 대상과 Map 내부 상태 이름을 rename 으로 바꾼다 (Arguments 등 내용은 건드리지 않음)."""
    for key in ("Next", "Default"):
        if key in state:
            state[key] = rename.get(state[key], state[key])
    for rule in state.get("Choices", []) + state.get("Catch", []):
        if "Next" in rule:
            rule["Next"] = rename.get(rule["Next"], rule["Next"])
    processor = state.get("ItemProcessor")
    if processor:
        processor["StartAt"] = rename.get(processor["StartAt"], processor["StartAt"])
        processor["States"] = {rename.get(name, name): _retarget(inner, rename)
                               for name, inner in processor["States"].items()}
    return state


def _app_harness(name: str, state: dict, prompts: dict, app_prompts: dict) -> None:
    """복제한 Harness 호출 상태에 애플리케이션 system prompt 와 도구 목록을 넣는다. 세션 ID·반복 수·시간 제한은 그대로."""
    args = state["Arguments"]
    text = args["SystemPrompt"][0]["Text"]
    replaced = {app_prompts[k] for k in APP_PROMPT_NAMES if prompts[k] == text}
    if len(replaced) != 1:
        raise ValueError(f"{name}: system prompt 가 hypothesize/verify/judge 중 하나와 정확히 대응하지 않습니다 "
                         f"(대응 {len(replaced)}개)")
    args["SystemPrompt"][0]["Text"] = replaced.pop()
    if args.get("AllowedTools") == _ALLOWED_EXPR:
        if name not in APP_PHASE_TOOLS:
            raise ValueError(f"{name}: 도구를 쓰는 단계인데 APP_PHASE_TOOLS 에 도구 목록이 없습니다")
        args["AllowedTools"] = list(APP_PHASE_TOOLS[name])
    elif args.get("Tools") != [] or args.get("AllowedTools") != []:
        raise ValueError(f"{name}: 도구 없는 단계의 Tools/AllowedTools 가 빈 목록이 아닙니다")


def _reachable(states: dict, start: str) -> set[str]:
    """start 에서 닿는 상태 이름 (최상위 전이 + 닿은 Map 의 내부 상태)."""
    seen, queue = set(), [start]
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        state = states[name]
        inner = _inner_states(state)
        for inner_name, inner_state in inner.items():
            seen.add(inner_name)
            outside = [t for t in _targets(inner_state) if t not in inner]
            if outside:
                raise ValueError(f"{name}.{inner_name}: Map 내부 상태가 밖으로 전이합니다 {outside}")
        queue += _targets(state)
    return seen


def _attach_app_branch(asl: dict, prompts: dict, app_prompts: dict) -> None:
    """build() 결과에 애플리케이션 분기를 붙인다. 기존 상태 중 바뀌는 것은 RouteIntake.Choices[0] 삽입 하나뿐이다."""
    states = asl["States"]
    missing = [n for n in APP_CLONED if n not in states]
    if missing:
        raise ValueError(f"복제할 상태가 없습니다: {missing}")
    inner = [n for name in APP_CLONED for n in _inner_states(states[name])]
    rename = {n: _APP_PREFIX + n for n in (*APP_CLONED, *inner)}
    new = {rename[name]: _retarget(copy.deepcopy(states[name]), {**rename, **_APP_REDIRECT})
           for name in APP_CLONED}
    for name, state in list(new.items()) + [kv for s in new.values() for kv in _inner_states(s).items()]:
        if state.get("Resource") == _HARNESS_RESOURCE:
            _app_harness(name, state, prompts, app_prompts)
    taken = set(_all_state_names(states))
    added = _all_state_names(new)
    clash = sorted(set(added) & taken) + sorted(n for n in set(added) if added.count(n) > 1)
    if clash:
        raise ValueError(f"상태 이름이 겹칩니다: {clash}")
    states.update(new)
    # 유일한 기존 상태 변경: STARTED 규칙 앞에 application 규칙 하나 (변수 Assign 은 기존 규칙과 같다)
    started = [rule for rule in states["RouteIntake"]["Choices"] if rule.get("Next") == "HealthCheck"]
    if len(started) != 1:
        raise ValueError("RouteIntake 에서 HealthCheck 로 가는 규칙이 하나가 아닙니다")
    states["RouteIntake"]["Choices"].insert(0, {"Condition": APP_ROUTE_CONDITION, "Next": _APP_ENTRY,
                                                "Assign": copy.deepcopy(started[0]["Assign"])})
    _check_app_branch(states)


def _check_app_branch(states: dict) -> None:
    """분기가 조치·승인·실행 상태에 닿지 않고, 공용 종료 상태 밖으로 새지 않으며, DB 도구 식을 쓰지 않는지 확인."""
    reach = _reachable(states, _APP_ENTRY)
    forbidden = sorted(reach & APP_FORBIDDEN)
    if forbidden:
        raise ValueError(f"애플리케이션 분기가 조치·승인·실행 상태에 닿습니다: {forbidden}")
    shared = {n for n in reach if not n.startswith(_APP_PREFIX)}
    if shared != _APP_SHARED:
        raise ValueError(f"애플리케이션 분기 밖으로 닿는 상태가 {sorted(_APP_SHARED)} 가 아닙니다: {sorted(shared)}")
    needle = json.dumps(_ALLOWED_EXPR, ensure_ascii=False)[1:-1]    # 직렬화된 상태 안에서의 모양 (따옴표 이스케이프)
    leaked = sorted(n for n, s in states.items()
                    if n.startswith(_APP_PREFIX) and needle in json.dumps(s, ensure_ascii=False))
    if leaked:
        raise ValueError(f"App 상태에 DB 엔진 도구 식이 남아 있습니다: {leaked}")


def build_with_app(prompts: dict, app_prompts: dict) -> dict:
    """DB 워크플로 + 애플리케이션 분기. app_prompts 키: hypothesize, verify, judge."""
    asl = build(prompts)
    _attach_app_branch(asl, prompts, app_prompts)
    return asl


def write(out_path: Path, prompts_dir: Path, app_enabled: bool = False) -> None:
    prompts = {name: (prompts_dir / f"{name}.md").read_text(encoding="utf-8")
               for name in ("hypothesize", "verify", "judge", "planner", "postcheck")}
    if app_enabled:
        app_prompts = {name: (prompts_dir / "application" / f"{name}.md").read_text(encoding="utf-8")
                       for name in APP_PROMPT_NAMES}
        asl = build_with_app(prompts, app_prompts)
    else:
        asl = build(prompts)
    out_path.write_text(json.dumps(asl, ensure_ascii=False, indent=1), encoding="utf-8")
