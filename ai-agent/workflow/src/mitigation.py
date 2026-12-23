"""
S2 단계: 계획 검증·정책 게이트, 승인 대기 등록, 검증(Verify).

  gate              : Planner 출력 → 단계별 분류(차단 / 승인 필요 / 사람 절차) → 승인 레코드(PENDING) 생성
                      무승인 실행 분류는 없다 (FR-GATE-01). reader 대상·CRITICAL·카탈로그 밖 조치는 차단.
                      실행할 수 있는 단계에 필수 설명만 빠져 있으면 (attempt 1 일 때) 아무것도 기록하지 않고
                      Planner 에게 다시 물을 문장(repair_message)을 돌려준다. 둘째 시도는 그대로 분류한다.
  register_approval : waitForTaskToken 토큰을 Journal 에 저장 (승인 Lambda 만 이 토큰을 쓴다)
  verify            : 실행 결과 + 처음 ABNORMAL 이던 점검을 다시 실행한 결과로 판정 (FR-VER)
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import boto3

from actions import ACTIONS, BLOCKED_KEYWORDS, HUMAN, normalize_params, params_hash, validate_params
from common import action_enabled, journal_put, notify, now_iso, language_fields, s3_put_json, step_log, table
from finalize import _extract_json, _harness_text

APPROVAL_TABLE = os.environ.get("APPROVAL_TABLE", "")
APPROVAL_TTL_SECONDS = int(os.environ.get("APPROVAL_TTL_SECONDS", "3600"))
MAX_EXEC_STEPS = 3
_ddb = boto3.resource("dynamodb")


def _approvals():
    return _ddb.Table(APPROVAL_TABLE)


def _classify(step: dict, target: dict) -> tuple[str, str]:
    """→ (class, reason). class: approval_required | human | blocked

    실행 단계는 카탈로그의 고정 SQL 템플릿 + 검증된 식별자만 쓰므로 자유 텍스트가 실행되지 않는다.
    차단 범주(DROP/TRUNCATE 등) 검사는 사람 절차 단계의 제목에 적용한다 (FR-GATE-02).
    """
    action = step.get("action")
    if action == HUMAN:
        title = str(step.get("title", "")).upper()
        hit = next((k.strip() for k in BLOCKED_KEYWORDS if k in title), None)
        if hit:
            return "blocked", f"차단 범주 조치: {hit}"
        return "human", "실행 수단이 없는 조치 (사람 절차)"
    spec = ACTIONS.get(action)
    if not spec:
        return "blocked", f"카탈로그에 없는 조치: {action}"
    if spec["engine"] != target["engine"]:
        return "blocked", f"{target['engine']} 대상에 {spec['engine']} 조치"
    errors = validate_params(action, step.get("params") or {})
    if errors:
        return "blocked", "; ".join(errors)
    if not spec["executable"]:
        return "human", "실행 권한이 정해지지 않은 조치 (OPEN-09) → 사람 절차"
    if target.get("role") not in ("writer", "single"):
        return "blocked", "writer 가 아닌 대상"
    if not action_enabled(str(target.get("cluster_id") or target.get("instance_id") or "")):
        return "human", "이 대상에는 조치 계정이 없습니다 (진단만 하는 대상) → 사람 절차"
    return "approval_required", f"위험도 {spec['risk']} (모든 조치는 승인 필요)"


_DESCRIPTIONS = ("rationale", "expected_effect", "rollback")
_CRITERIA = ("pre_validate", "post_validate")


def _missing_fields(step: dict) -> list[str]:
    """실행 단계에 반드시 있어야 하는 설명 · 검증 기준 가운데 비어 있는 것 (planner 프롬프트의 12번 규칙)."""
    missing = [field for field in _DESCRIPTIONS if not str(step.get(field) or "").strip()]
    missing += [field for field in _CRITERIA
                if not isinstance(step.get(field), list) or not any(str(x).strip() for x in step[field])]
    return missing


def _plan_evidence_error(step: dict, view: dict) -> str | None:
    """Check provenance/required fields; the reviewer still checks the remedy's suitability."""
    finding = next((f for f in view.get("findings", []) if f.get("id") == step.get("finding_id")), None)
    if not finding or finding.get("role") not in ("root_cause", "contributing"):
        return "확인된 원인/기여 요인과 연결되지 않은 조치"
    ids = step.get("observation_ids")
    eligible = {o["id"] for o in view.get("observations", []) if not o.get("unverified")}
    if not isinstance(ids, list) or not ids or any(not isinstance(i, str) or i not in eligible or i not in finding.get("observation_ids", []) for i in ids):
        return "조치를 뒷받침하는 해당 결과의 관찰 연결이 없음"
    missing = _missing_fields(step)
    if missing:
        kind = "필수 조치 설명 누락" if missing[0] in _DESCRIPTIONS else "필수 조치 검증 기준 누락"
        return f"{kind}: {missing[0]}"
    return None


def _plan_repair_message(steps: list[dict]) -> str:
    """빠진 항목만 채워 같은 계획을 다시 내라는 요청 (같은 Planner 세션에 한 번만 보낸다).

    조치 · 인자 · 근거 연결은 바꾸지 말라고 적지만 믿지는 않는다: 다시 온 계획도 게이트가 처음부터 분류한다.
    """
    lines = [f"- {step['step_id']} ({step.get('action')}, {str(step.get('title') or '')[:80]}): "
             + ", ".join(_missing_fields(step)) for step in steps]
    return ("직전에 출력한 조치 계획에서 아래 단계의 필수 항목이 비어 있습니다. 비어 있는 단계는 실행 후보에서 빠지고 사람 검토로만 "
            "남습니다.\n" + "\n".join(lines) + "\n같은 계획을 JSON 하나로 다시 출력하세요. 단계의 수와 순서, action, params, "
            "finding_id, observation_ids 는 그대로 두고, 비어 있는 항목만 조사 결과에 근거해 채웁니다. rationale · "
            "expected_effect · rollback 은 문자열, pre_validate · post_validate 는 항목이 하나 이상인 배열입니다. "
            "설명 문장이나 코드 펜스는 붙이지 않습니다.")


def _well_formed(plan) -> bool:
    """계획으로 쓸 수 있는 모양인가: steps 가 비어 있지 않은 객체의 목록."""
    return (isinstance(plan, dict) and isinstance(plan.get("steps"), list) and bool(plan["steps"])
            and all(isinstance(step, dict) for step in plan["steps"]))


def _classify_steps(plan: dict, target: dict, view: dict) -> tuple[list, list]:
    """계획의 단계(앞의 6개)를 분류한다. → ([(단계, 분류, 이유)], [필수 설명만 빠진 실행 단계])."""
    classified, incomplete = [], []
    for i, step in enumerate(plan["steps"][:6], 1):
        step = dict(step)
        step["step_id"] = f"S{i}"
        step["params"] = normalize_params(step.get("action"), step.get("params") or {})
        cls, reason = _classify(step, target)
        if cls == "approval_required":
            # New investigations require a traceable cause → observation → action chain.
            # Older in-flight plans retain their previous policy contract.
            evidence_error = _plan_evidence_error(step, view) if view.get("schema_version") == 2 else None
            if evidence_error:
                cls, reason = "human", f"{evidence_error} → 실행하지 않고 사람 검토"
                if evidence_error.startswith(("필수 조치 설명 누락", "필수 조치 검증 기준 누락")):
                    incomplete.append(step)       # 근거 연결은 맞고 설명만 빠졌다: 다시 물으면 실행 후보가 될 수 있다
        classified.append((step, cls, reason))
    return classified, incomplete


def gate(event: dict) -> dict:
    started = time.time()
    incident_id, target = event["incident_id"], event["target"]
    plan = _extract_json(_harness_text(event.get("harness_output")))
    # 둘째 시도 (Planner 에게 다시 물은 뒤): 다시 받은 답을 쓸 수 없으면 처음 계획으로 분류한다. 다시 묻기는 계획을
    # 더 낫게 할 수는 있어도, 처음 계획에서 승인받을 수 있던 단계를 잃게 해서는 안 된다
    first = None
    if event.get("attempt") == 2 and event.get("fallback_output") is not None:
        first = _extract_json(_harness_text(event.get("fallback_output")))
        first = first if _well_formed(first) else None
    used_first = ""
    if first is not None and not _well_formed(plan):
        plan, first, used_first = first, None, "the reply to the repair request was not a usable plan"
    if not plan or not isinstance(plan.get("steps"), list):
        journal_put(incident_id, "PLAN", {"state": "invalid", "reason": "Planner 출력에서 계획 JSON 을 찾지 못함"})
        return {"executable_steps": [], "human_steps": [], "blocked_steps": [], "plan_valid": False}
    db_id = target.get("cluster_id") or target.get("instance_id")
    requested_at = datetime.now(timezone.utc)
    expires_at = (requested_at + timedelta(seconds=APPROVAL_TTL_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    executable, human, blocked = [], [], []
    investigation = table().get_item(Key={"pk": incident_id, "sk": "INV"}).get("Item") or {}
    view = investigation.get("result_view") or {}
    try:
        classified, incomplete = _classify_steps(plan, target, view)
    except Exception as error:          # noqa: BLE001 — 다시 받은 계획의 단계를 읽다 난 오류: 처음 계획이 있으면 그것을 쓴다
        if first is None:
            raise
        plan, first, used_first = first, None, f"the repaired plan could not be classified ({type(error).__name__})"
        classified, incomplete = _classify_steps(plan, target, view)
    if first is not None:
        # 다시 받은 계획이 모양은 맞아도 승인받을 수 있는 단계가 처음 계획보다 적으면 처음 계획을 쓴다
        approvable = lambda rows: sum(1 for _, cls, _ in rows if cls == "approval_required")      # noqa: E731
        try:
            first_rows, first_incomplete = _classify_steps(first, target, view)
        except Exception:               # noqa: BLE001 — 처음 계획은 첫 게이트를 지나왔다: 여기서 못 읽으면 견주지 않는다
            first_rows = None
        if first_rows is not None and approvable(first_rows) > approvable(classified):
            plan, classified, incomplete = first, first_rows, first_incomplete
            used_first = "the repaired plan has fewer steps that can be approved"
    if used_first:
        step_log(incident_id, "gate", started, first_plan_used=used_first)

    # 첫 시도에서 설명만 빠진 실행 단계가 있으면 Planner 에게 한 번 다시 묻는다. 승인 레코드와 계획 기록은 만들지 않는다
    # (둘째 게이트가 같은 ID 로 만든다). attempt 를 주지 않는 예전 상태 머신은 전과 같이 한 번에 분류한다
    if event.get("attempt") == 1 and incomplete:
        s3_put_json(f"journal/{incident_id}/plan/plan-attempt1.json", plan)
        step_log(incident_id, "gate", started, repair=len(incomplete),
                 missing=sorted({field for step in incomplete for field in _missing_fields(step)}))
        return {"plan_valid": True, "executable_steps": [], "human_steps": [], "blocked_steps": [],
                "repair_message": _plan_repair_message(incomplete)}
    s3_put_json(f"journal/{incident_id}/plan/plan.json", plan)

    for step, cls, reason in classified:
        step["gate"] = {"class": cls, "reason": reason}
        if cls == "approval_required" and len(executable) >= MAX_EXEC_STEPS:
            cls, step["gate"] = "human", {"class": "human", "reason": f"실행 단계 상한({MAX_EXEC_STEPS}) 초과"}
        if cls == "approval_required":
            spec = ACTIONS[step["action"]]
            gparams = spec["guard_params"](step["params"])
            approval_id = f"{incident_id}-{step['step_id']}"
            step.update({"approval_id": approval_id, "policy_action": spec["policy_action"], "risk_level": spec["risk"],
                         "guard_params": gparams, "db_identifier": db_id})
            # action_guard._consume_approval 이 읽는 형식 (request_id, status, instance, action_name, params_hash, ...)
            _approvals().put_item(Item={
                "request_id": approval_id, "status": "PENDING", "instance": db_id,
                "action_name": spec["policy_action"], "params_hash": params_hash(spec["policy_action"], db_id, gparams),
                "requested_at": requested_at.isoformat(), "ttl_seconds": str(APPROVAL_TTL_SECONDS),
                "incident_id": incident_id, "step_id": step["step_id"], "engine": target["engine"],
                "detail": json.dumps(step, ensure_ascii=False, default=str),
                "ttl": int(time.time()) + 7 * 86400,
            }, ConditionExpression="attribute_not_exists(request_id)")
            executable.append(step)
        elif cls == "human":
            human.append(step)
        else:
            blocked.append(step)

    journal_put(incident_id, "PLAN", {"state": "valid", "summary": plan.get("summary", ""),
                                      "executable_steps": executable, "human_steps": human, "blocked_steps": blocked,
                                      "approval_expires_at": expires_at if executable else None})

    # 검증에 다시 돌릴 점검 = 처음 ABNORMAL 이던 항목
    hc = table().get_item(Key={"pk": incident_id, "sk": "HC"}).get("Item") or {}
    abnormal_ids = [r["id"] for r in hc.get("results", []) if r.get("status") == "ABNORMAL"]
    step_log(incident_id, "gate", started, executable=len(executable), human=len(human), blocked=len(blocked))
    return {"plan_valid": True, "executable_steps": executable, "human_steps": human, "blocked_steps": blocked,
            "approval_expires_at": expires_at, "abnormal_check_ids": abnormal_ids}


def register_approval(event: dict) -> dict:
    """승인 대기 시작: task token 을 Journal 에 저장. 콘솔은 이 항목을 보고 승인 화면을 띄운다."""
    incident_id = event["incident_id"]
    journal_put(incident_id, "APPROVAL", {"state": "WAITING", "task_token": event["task_token"],
                                          "step_ids": [s["step_id"] for s in event["steps"]],
                                          "expires_at": event["expires_at"], "waiting_since": now_iso()})
    table().update_item(Key={"pk": incident_id, "sk": "META"}, UpdateExpression="SET #s = :s",
                        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "AWAITING_APPROVAL"})
    lines = [f"- {s['step_id']} {s.get('action')} {json.dumps(s.get('params', {}), ensure_ascii=False, default=str)} "
             f"(위험도 {s.get('risk_level', s.get('risk', ''))})" for s in event["steps"]]
    notify(f"[DBOps] 승인 요청 · {incident_id}",
           f"{incident_id} 조치 승인이 필요합니다. 만료 {event['expires_at']}\n\n" + "\n".join(lines) +
           f"\n\n로컬 콘솔에서 승인/거절: #/incident/{incident_id}")
    return {"registered": True}


def expire_approval(event: dict) -> dict:
    """승인 시간 초과: 남은 PENDING 레코드를 EXPIRED 로 바꾼다 (FR-APR-05)."""
    incident_id = event["incident_id"]
    for s in event.get("steps", []):
        try:
            _approvals().update_item(Key={"request_id": s["approval_id"]}, UpdateExpression="SET #s = :e",
                                     ConditionExpression="#s = :p", ExpressionAttributeNames={"#s": "status"},
                                     ExpressionAttributeValues={":e": "EXPIRED", ":p": "PENDING"})
        except _ddb.meta.client.exceptions.ConditionalCheckFailedException:
            pass
    journal_put(incident_id, "APPROVAL", {"state": "EXPIRED", "decided_at": now_iso(), "approved": [], "rejected": []})
    return {"approved": [], "rejected": [], "expired": True}


# ───────────────────────────── 조치 후 확인 ─────────────────────────────
#  1) 조치별 고정 확인: 실행기가 남긴 실행 전후 상태로 코드가 바로 판정 (실행 직후 화면에 표시)
#  2) 성공 기준 확인: 계획의 post_validate 를 에이전트가 읽기 전용 도구로 조회 (Postcheck 단계)
#  3) 재점검: 처음 ABNORMAL 이던 Health Check 재실행 (verify, 기존)

VACUUM_PASS_RATIO = 0.1   # 실행 후 dead tuple 이 실행 전의 10% 이하
POSTCHECK_BUDGET = 4


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _check(step, name, expected, actual, ok):
    return {"step_id": step.get("step_id"), "action": step.get("action"), "check": name, "expected": expected,
            "actual": actual, "outcome": "UNKNOWN" if ok is None else ("PASS" if ok else "FAIL")}


def action_checks(exec_results: list[dict]) -> list[dict]:
    """조치마다 결과가 실제로 일어났는지 실행 전후 값으로 판정한다. 판단할 값이 없으면 UNKNOWN."""
    out = []
    for r in exec_results or []:
        if not isinstance(r, dict):
            continue
        action, before, after = r.get("action"), r.get("before") or {}, r.get("after") or {}
        if r.get("status") != "EXECUTED":
            out.append(_check(r, "실행", "EXECUTED", f"{r.get('status')} {str(r.get('reason') or '')[:120]}".strip(), False))
            continue
        if action == "PG_VACUUM_ANALYZE":
            b, a = _num(before.get("n_dead_tup")), _num(after.get("n_dead_tup"))
            ok = None if b is None or a is None else (a <= max(b * VACUUM_PASS_RATIO, 0) or a == 0)
            out.append(_check(r, "dead tuple 회수", f"실행 전의 {int(VACUUM_PASS_RATIO * 100)}% 이하",
                              f"{_fmt_int(b)} → {_fmt_int(a)}", ok))
            bv, av = before.get("last_vacuum"), after.get("last_vacuum")
            out.append(_check(r, "last_vacuum 갱신", "실행 시각으로 바뀜", f"{bv or '-'} → {av or '-'}",
                              None if av is None else av != bv))
        elif action == "PG_ANALYZE":
            bv, av = before.get("last_analyze"), after.get("last_analyze")
            out.append(_check(r, "last_analyze 갱신", "실행 시각으로 바뀜", f"{bv or '-'} → {av or '-'}",
                              None if av is None else av != bv))
        elif action == "PG_TERMINATE_BACKEND":
            gone = after.get("exists") is False
            out.append(_check(r, "대상 세션 종료", "세션 없음",
                              "없음" if gone else f"남아 있음 ({after.get('state')})", None if not after else gone))
        elif action == "PG_REINDEX_CONCURRENTLY":
            idx = (after.get("indexes") or [{}])[0]
            out.append(_check(r, "인덱스 유효", "valid", str(idx.get("valid")),
                              None if "valid" not in idx else bool(idx.get("valid"))))
        elif action in ("MY_KILL_BLOCKING", "MY_ANALYZE_TABLE", "MY_OPTIMIZE_TABLE", "MY_ADD_INDEX_INPLACE"):
            res = r.get("result") or {}
            out.append(_check(r, "실행 결과", "SUCCESS", str(res.get("status")), str(res.get("status")).upper() == "SUCCESS"))
    return out


def _fmt_int(v):
    return "-" if v is None else f"{int(v):,}"


def action_check(event: dict) -> dict:
    """실행 직후 1) 조치별 고정 확인을 기록 (60초 재점검을 기다리지 않고 화면에 바로 보인다)."""
    checks = action_checks(event.get("exec_results") or [])
    journal_put(event["incident_id"], "ACTIONCHECK", {"checks": checks, "checked_at": now_iso()})
    return {"checks": checks}


def postcheck_input(event: dict) -> dict:
    """2) 성공 기준 확인 입력. 실행된 단계의 post_validate 만 넘긴다. 실행된 단계가 없으면 건너뛴다."""
    incident_id = event["incident_id"]
    results = {r.get("step_id"): r for r in event.get("exec_results") or [] if isinstance(r, dict)}
    steps = []
    for s in event.get("approved") or []:
        r = results.get(s.get("step_id")) or {}
        if r.get("status") != "EXECUTED":
            continue
        steps.append({"step_id": s.get("step_id"), "title": s.get("title"), "action": s.get("action"),
                      "params": s.get("params"), "post_validate": s.get("post_validate") or [],
                      "executed_at": r.get("executed_at"), "before": r.get("before"), "after": r.get("after")})
    if not steps:
        return {"run": False}
    message = {"incident_id": incident_id, **language_fields(event.get("language")),
               "target": event.get("target"), "executed_steps": steps,
               "action_checks": action_checks(list(results.values())), "budget": POSTCHECK_BUDGET}
    return {"run": True, "session_id": f"{incident_id}-postcheck",
            "message": json.dumps(message, ensure_ascii=False, default=str)}


def _postcheck_results(incident_id: str, output) -> dict:
    """에이전트 확인 결과를 읽는다. 실제로 부르지 않은 도구의 확인은 미검증으로 표시한다."""
    if not output:
        return {"state": "skipped", "checks": []}
    doc = _extract_json(_harness_text(output))
    if not isinstance(doc, dict) or not isinstance(doc.get("checks"), list):
        return {"state": "invalid", "checks": [], "reason": "조치 후 확인 출력 계약 위반"}
    import reasoning  # noqa: PLC0415  (순환 import 방지)
    used = reasoning._tools_by_phase(incident_id).get("postcheck", set())  # noqa: SLF001
    checks = []
    for c in doc["checks"][:12]:
        if not isinstance(c, dict):
            continue
        outcome = str(c.get("outcome") or "").lower()
        outcome = outcome if outcome in ("pass", "fail", "unclear") else "unclear"
        tool = reasoning._tool_name(c.get("tool"))  # noqa: SLF001
        unverified = tool not in used
        checks.append({"step_id": c.get("step_id"), "criterion": str(c.get("criterion") or "")[:300],
                       "tool": tool, "observed": str(c.get("observed") or "")[:300],
                       "outcome": "unclear" if unverified else outcome, "unverified": unverified})
    return {"state": "done", "checks": checks, "summary": str(doc.get("summary") or "")[:500]}


# ───────────────────────────── 검증 ─────────────────────────────

def verify(event: dict) -> dict:
    started = time.time()
    incident_id = event["incident_id"]
    exec_results = event.get("exec_results") or []
    after = {r["id"]: r for r in (event.get("after_checks") or [])}
    hc = table().get_item(Key={"pk": incident_id, "sk": "HC"}).get("Item") or {}
    before = {r["id"]: r for r in hc.get("results", [])}

    comparisons = []
    for cid, a in after.items():
        b = before.get(cid, {})
        if a.get("status") == "UNKNOWN":
            outcome = "INSUFFICIENT_DATA"
        elif a.get("status") == "OK":
            outcome = "IMPROVED"
        else:
            outcome = "NOT_IMPROVED"
        comparisons.append({"id": cid, "title": a.get("title"), "before": b.get("value"), "after": a.get("value"),
                            "before_status": b.get("status"), "after_status": a.get("status"), "outcome": outcome})

    executed = [r for r in exec_results if r.get("status") == "EXECUTED"]
    failed = [r for r in exec_results if r.get("status") != "EXECUTED"]
    required = {cid for cid, check in before.items() if check.get("status") == "ABNORMAL"}
    missing = required - set(after)
    if failed:
        verdict, basis = "EXECUTION_FAILED", f"실행되지 않았거나 결과 불명인 단계 {len(failed)}개"
    elif not executed:
        verdict, basis = "INSUFFICIENT_DATA", "성공한 실행 기록이 없어 복구로 판정하지 않음"
    elif missing:
        verdict, basis = "INSUFFICIENT_DATA", f"필수 재점검 결과 누락: {', '.join(sorted(missing))}"
    elif not comparisons:
        verdict, basis = "INSUFFICIENT_DATA", "비교할 ABNORMAL 점검이 없음"
    elif required and all(c["outcome"] == "IMPROVED" for c in comparisons):
        verdict, basis = "RESOLVED", "처음 ABNORMAL 이던 점검이 모두 OK"
    elif any(c["outcome"] == "IMPROVED" for c in comparisons):
        verdict, basis = "IMPROVED_UNCONFIRMED", "일부 점검만 OK (Resolved 로 판정하지 않음)"
    elif any(c["outcome"] == "INSUFFICIENT_DATA" for c in comparisons):
        verdict, basis = "INSUFFICIENT_DATA", "검증 점검 데이터 없음"
    else:
        verdict, basis = "NOT_IMPROVED", "ABNORMAL 점검이 그대로"

    checks = action_checks(exec_results)
    post = _postcheck_results(incident_id, event.get("postcheck_output"))
    # 점검은 OK 여도 조치 자체가 일어나지 않았거나 성공 기준이 실패하면 해결로 보지 않는다
    failed_checks = [c for c in checks if c["outcome"] == "FAIL"] + [c for c in post["checks"] if c["outcome"] == "fail"]
    if verdict == "RESOLVED" and failed_checks:
        verdict, basis = "IMPROVED_UNCONFIRMED", f"점검은 OK 이나 조치 후 확인 {len(failed_checks)}건 실패"

    result = {"verdict": verdict, "verdict_basis": basis, "comparisons": comparisons,
              "executed": [r.get("step_id") for r in executed], "failed": [r.get("step_id") for r in failed],
              "exec_results": exec_results, "action_checks": checks, "postcheck": post}
    journal_put(incident_id, "VERIFY", result)
    step_log(incident_id, "verify", started, verdict=verdict)
    return {"verdict": verdict}
