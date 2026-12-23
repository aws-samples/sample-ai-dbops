"""
DBOps 조사 단계: 원인 후보 생성 → 후보별 검증 → 근거 검증 → 판정. 이 모듈은 단계 사이의 결정론 부분이다.

  hypothesize_input : Health Check 요약 + 컨텍스트 + 사람의 steering → 가설 생성 입력
  parse_hypotheses  : 가설 생성 출력 검증 (2~4개, id 형식, 반증 계획 필수) → 가설별 검증 입력 목록
  judge_input       : 가설별 검증 결과를 모으고 **반증 단계를 워크플로로 강제**한다
                        - 반증 조회(evidence_against_checked)가 없는 supported → inconclusive 로 강등
                        - 반증 항목의 outcome: holds(가설 유지) / contradicts(모순) / unclear. contradicts 가 있거나
                          holds 가 없으면 supported → inconclusive. outcome 누락은 unclear
                        - 근거가 인용한 도구가 그 검증 세션의 실제 도구 호출 기록(hook PROGRESS)에 없으면 '기록 없는 근거'로 표시
                        - 검증 실패(Harness 오류·출력 계약 위반) → inconclusive
                      → 판정 입력 (workflow_checks 포함). 판정에는 지지·보류 가설만 넘기고, 반증된 가설은
                        한 줄 목록(rejected)만 준다. 반증된 가설은 판정 후 merge_rejected 가 결과에 다시 붙인다
  enforce_final     : 판정 결과의 root cause 가 위 규칙을 만족하는지 다시 확인 (finalize.parse 가 호출)

steering: 콘솔이 S3 journal/<id>/steer/ 에 남긴 사람의 지시. 가설 생성·검증·판정 입력에 넣는다.
"""

import copy
import json
import hashlib
import re
import time

import boto3
from boto3.dynamodb.conditions import Key

from common import JOURNAL_BUCKET, journal_put, language_fields, s3_put_json, step_log, table
from finalize import _extract_json, _harness_text, _walk

_s3 = boto3.client("s3")
HYP_RE = re.compile(r"^H\d{1,2}$")
PERSPECTIVES = {"past_pattern", "baseline_anomaly", "change_correlation", "dependency", "resource_constraint"}
HYPOTHESIZE_BUDGET = 4   # 속도: 6→4 (가설 생성 단계 1m49s 실측)
VERIFY_BUDGET = 4   # 속도: 6→4 (검증 단계 1m51s 실측)
SHARED_LIMIT = 6 * 1024        # 가설 생성 단계 조회 결과를 검증 세션에 공유할 때 크기 상한
SHARED_PREVIEW = 1200
MIN_HYP, MAX_HYP = 2, 4
CONTEXT_LIMIT = 10 * 1024
# 근거 출처로 도구 이름 대신 쓸 수 있는 값 (워크플로가 이미 수집한 데이터)
NON_TOOL_SOURCES = {"health_check", "context", "조사 결과", "컨텍스트", "health check", "investigation result", "investigation results"}
OUTCOMES = {"holds", "contradicts", "unclear"}
# Gateway 대상별 도구 이름 접두사 (PROGRESS 의 tool = <대상>___<도구>). 근거의 도구 이름을 비교할 때 뗀다
_TOOL_PREFIXES = ("diag___", "appsignals___")
_APP_TOOL_PREFIX = "appsignals___"
_APP_TOOL_ERROR = "APPSIGNALS_TOOL_ERROR"


def steering(incident_id: str) -> list[dict]:
    resp = _s3.list_objects_v2(Bucket=JOURNAL_BUCKET, Prefix=f"journal/{incident_id}/steer/")
    out = []
    for o in sorted(resp.get("Contents", []), key=lambda x: x["Key"])[-10:]:
        try:
            rec = json.loads(_s3.get_object(Bucket=JOURNAL_BUCKET, Key=o["Key"])["Body"].read())
            out.append({"at": rec.get("at"), "text": str(rec.get("text", ""))[:1000]})
        except Exception:
            continue
    return out


def _context_brief(ctx: dict) -> dict:
    """가설·검증 입력용 컨텍스트 요약 (크기 상한)."""
    brief = {k: ctx.get(k) for k in ("topology", "recent_changes", "alarms", "past_incidents", "runtime_clients", "gaps")}
    for key, n in (("recent_changes", 25), ("runtime_clients", 8), ("alarms", 10)):
        while len(json.dumps(brief, ensure_ascii=False, default=str)) > CONTEXT_LIMIT and len(brief.get(key) or []) > n // 3:
            brief[key] = (brief.get(key) or [])[: max(n // 3, len(brief[key]) // 2)]
    return brief


# ───────────────────────────── 가설 생성 ─────────────────────────────

def hypothesize_input(event: dict) -> dict:
    base = json.loads(event["investigator_message"])
    context = _context_brief(event.get("context") or {})
    msg = {**base, "context": context,
           "steering": steering(base["incident_id"]), "budget": {"max_tool_calls": HYPOTHESIZE_BUDGET},
           "available_trigger_evidence": sorted(_available_evidence(base, context, []))}
    return {"message": json.dumps(msg, ensure_ascii=False, default=str)}


def _validate_hypotheses(doc: dict, available: set[str] | None = None) -> list[str]:
    errors = []
    hyps = doc.get("hypotheses")
    if not isinstance(hyps, list) or not MIN_HYP <= len(hyps) <= MAX_HYP:
        return [f"hypotheses 는 {MIN_HYP}~{MAX_HYP}개 배열이어야 합니다"]
    seen, mechanisms, statements = set(), set(), set()
    for i, h in enumerate(hyps):
        if not isinstance(h, dict):
            errors.append(f"hypotheses[{i}] 는 객체")
            continue
        hid = str(h.get("id", ""))
        if not HYP_RE.match(hid) or hid in seen:
            errors.append(f"hypotheses[{i}].id '{hid}' 는 H1, H2 … 형식이고 겹치지 않아야 합니다")
        seen.add(hid)
        mechanism = str(h.get("causal_key") or "").strip().lower()
        if not mechanism or mechanism in mechanisms:
            errors.append(f"{hid}: 서로 다른 원인 메커니즘의 causal_key 가 필요합니다")
        mechanisms.add(mechanism)
        statement = re.sub(r"\s+", "", str(h.get("statement") or "")).lower()
        if statement in statements:
            errors.append(f"{hid}: 같은 원인 문장을 중복 생성했습니다")
        statements.add(statement)
        if i >= 2:
            refs = h.get("trigger_evidence")
            if not str(h.get("distinct_reason") or "").strip():
                errors.append(f"{hid}: 추가 후보가 기존 두 설명과 다른 이유(distinct_reason)가 필요합니다")
            if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or r not in (available or set()) for r in refs):
                errors.append(f"{hid}: 추가 후보는 실제 수집 출처 trigger_evidence 를 지정해야 합니다")
        if not str(h.get("statement", "")).strip():
            errors.append(f"{hid}: statement 가 비었습니다")
        if not isinstance(h.get("refute_plan"), list) or not h["refute_plan"]:
            errors.append(f"{hid}: refute_plan(반증 계획)이 필요합니다")
    return errors


def _available_evidence(base: dict, context: dict, shared: list[dict]) -> set[str]:
    refs = {r["id"] for r in base.get("health_check", {}).get("results", [])
            if r.get("id") and r.get("status") != "UNKNOWN"}
    refs.update(f"context.recent_changes:{i}" for i, _ in enumerate(context.get("recent_changes") or []))
    refs.update(r["tool"] for r in shared if r.get("tool"))
    return refs


def parse_hypotheses(event: dict) -> dict:
    started = time.time()
    incident_id = event["incident_id"]
    text = _harness_text(event.get("harness_output"))
    doc = _extract_json(text)
    base = json.loads(event["investigator_message"])
    shared = _shared_observations(incident_id)
    available = _available_evidence(base, _context_brief(event.get("context") or {}), shared)
    errors = ["마지막 메시지에서 JSON 객체를 찾지 못했습니다"] if doc is None else _validate_hypotheses(doc, available)
    s3_put_json(f"journal/{incident_id}/hyp/attempt-{event.get('attempt', 1)}.json", {"text": text, "errors": errors})
    if errors:
        return {"valid": False, "errors": errors[:10],
                "repair_message": "직전 출력이 가설 생성 출력 계약을 어겼습니다. 도구를 다시 호출하지 말고 JSON 하나로 다시 출력하세요.\n- "
                                  + "\n- ".join(errors[:10]) + "\n사용 가능한 추가 후보 출처: " + ", ".join(sorted(available))}
    hyps = doc["hypotheses"]
    for h in hyps:
        if h.get("perspective") not in PERSPECTIVES:
            h["perspective"] = "baseline_anomaly"
        # 검증 입력이 커지지 않게 계획은 3개, 문장은 300자까지만 넘긴다
        for k in ("support_plan", "refute_plan"):
            h[k] = [str(x)[:300] for x in (h.get(k) or [])][:3]
        for k in ("statement", "why_plausible"):
            if isinstance(h.get(k), str):
                h[k] = h[k][:300]
    journal_put(incident_id, "HYP", {"symptom_summary": str(doc.get("symptom_summary", ""))[:600],
                                     "scope": doc.get("scope"), "notes": str(doc.get("notes", ""))[:600],
                                     "hypotheses": hyps})
    ctx = _context_brief(event.get("context") or {})
    steer = steering(incident_id)
    hc = base.get("health_check", {})
    hc_brief = {"counts": hc.get("counts"),
                "results": [r for r in hc.get("results", []) if r.get("status") != "OK"]}
    items = []
    for h in hyps:
        others = [{"id": o["id"], "statement": o.get("statement")} for o in hyps if o is not h]
        msg = {"incident_id": incident_id, **language_fields(base.get("language")),
               "hypothesis": h, "other_hypotheses": others, "target": base["target"],
               "symptom": base.get("symptom", ""), "incident_window": base.get("incident_window"),
               "health_check": hc_brief, "context": ctx, "steering": steer,
               "already_observed": shared, "budget": {"max_tool_calls": VERIFY_BUDGET}}
        items.append({"id": h["id"], "session_id": f"{incident_id}-verify-{h['id'].lower()}",
                      "message": json.dumps(msg, ensure_ascii=False, default=str)})
    step_log(incident_id, "hypothesize", started, hypotheses=len(hyps))
    return {"valid": True, "items": items, "hypotheses": hyps}


VERIFY_REPAIR = ("직전 출력이 검증 출력 계약(JSON 객체 하나)을 어겼습니다. 도구를 다시 호출하지 말고, 이 세션에서 이미 "
                 "조회한 결과만으로 같은 검증 결론을 출력 계약 JSON 하나로만 다시 출력하세요. 코드 펜스·설명 문장 없이, "
                 "근거 항목 각 3개 이하, 문자열 300자 이하.")


def verify_valid(event: dict) -> dict:
    """검증 세션 출력이 JSON 계약을 만족하는지 확인. 아니면 같은 세션에 1회 재요청하도록 표시한다.
    (재요청 없이 버리면 실제로 조회한 근거까지 사라져 가설이 inconclusive 로 떨어진다)"""
    v = _extract_json(_harness_text(event.get("output")))
    ok = isinstance(v, dict) and v.get("status") in ("supported", "refuted", "inconclusive")
    return {"id": event.get("id"), "session_id": event.get("session_id"), "output": event.get("output"),
            "valid": bool(ok), "repair_message": VERIFY_REPAIR}


# ───────────────────────────── 검증 결과 모으기 (반증 강제) ─────────────────────────────

def _progress_rows(incident_id: str) -> list[dict]:
    """First-page-only reads silently lose evidence in longer investigations."""
    rows, cursor = [], None
    while True:
        args = {"KeyConditionExpression": Key("pk").eq(incident_id) & Key("sk").begins_with("PROGRESS#")}
        if cursor:
            args["ExclusiveStartKey"] = cursor
        response = table().query(**args)
        rows.extend(response.get("Items", []))
        cursor = response.get("LastEvaluatedKey")
        if not cursor:
            return rows


def _app_tool_failed(row: dict) -> bool:
    """Application Signals 도구(appsignals___*)의 실패 표시. MCP 서버 래퍼는 실패 문구를 APPSIGNALS_TOOL_ERROR 로 시작한다.
    hook 이 MCP 오류 결과를 status/result_has_error 로 남기는지와 무관하게 실패 호출을 근거에서 뺀다. 다른 도구 행에는 적용하지 않는다."""
    return (str(row.get("tool") or "").startswith(_APP_TOOL_PREFIX)
            and _APP_TOOL_ERROR in str(row.get("result_preview") or ""))


_AMP_TOOLS = frozenset({"query_prometheus", "get_window_top_sql", "get_prometheus_engine_metrics"})


def _amp_result_failed(row: dict) -> bool:
    """AMP 도구(query_prometheus 등)는 실패를 루트의 error/error_code, status != success 로 돌려주면서 호출 자체는 done 으로 남는다.
    그 결과를 근거로 세지 않는다. result_preview 가 JSON 객체로 읽힐 때만 보며, 다른 도구 행에는 적용하지 않는다."""
    if _tool_name(row.get("tool")) not in _AMP_TOOLS:
        return False
    preview = row.get("result_preview")
    if not isinstance(preview, str):
        return False
    try:
        doc = json.loads(preview)
    except ValueError:
        return False
    return isinstance(doc, dict) and (bool(doc.get("error")) or bool(doc.get("error_code"))
                                      or doc.get("status") not in (None, "success", "UNKNOWN"))


def _successful(row: dict) -> bool:
    return (row.get("status") == "done" and not row.get("result_has_error") and not row.get("error")
            and not _app_tool_failed(row) and not _amp_result_failed(row))


def _shared_observations(incident_id: str) -> list[dict]:
    """가설 생성 세션이 이미 조회한 결과 (검증 세션이 같은 조회를 반복하지 않도록). 시각을 함께 넘긴다."""
    try:  # 공유는 토큰 절감용 부가 기능이라 조회 실패가 조사를 막지 않게 한다
        progress = _progress_rows(incident_id)
    except Exception:
        return []
    rows = sorted((it for it in progress if it.get("phase") == "hypothesize" and _successful(it)),
                  key=lambda it: str(it.get("started_at", "")))
    out, size = [], 0
    for it in rows:
        rec = {"tool": _tool_name(it.get("tool")), "input": it.get("input"),
               "tool_use_id": str(it.get("sk", "")).removeprefix("PROGRESS#"), "result_ref": it.get("result_ref"),
               "collected_at": it.get("ended_at"), "result_preview": str(it.get("result_preview", ""))[:SHARED_PREVIEW],
               "preview_only": True}
        n = len(json.dumps(rec, ensure_ascii=False, default=str))
        if size + n > SHARED_LIMIT:
            break
        out.append(rec)
        size += n
    return out


def _tools_by_phase(incident_id: str, rows: list[dict] | None = None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for it in rows if rows is not None else _progress_rows(incident_id):
        if _successful(it):
            out.setdefault(str(it.get("phase", "")), set()).add(_tool_name(it.get("tool")))
    return out


def _tool_name(tool) -> str:
    """'diag___get_x(throughput)' → 'get_x' (모델이 도구 이름 뒤에 인자 설명을 붙이는 경우)."""
    raw = re.sub(r"^already_observed\s*:\s*", "", str(tool or "").strip())
    for prefix in _TOOL_PREFIXES:   # Gateway 대상 접두사 하나만 뗀다 (diag = DB 진단, appsignals = Application Signals)
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    return re.split(r"[\s(:]", raw, maxsplit=1)[0]


def _tool_known(tool: str, used: set[str]) -> bool:
    raw = str(tool or "").strip()
    t = _tool_name(raw)
    return raw.lower() in NON_TOOL_SOURCES or t.lower() in NON_TOOL_SOURCES or t.startswith("HC-") or t in used


def _enforce_verification(v: dict, used: set[str], checks: list[str], shared: set[str] | None = None) -> dict:
    """지지 근거는 자기 세션 호출 + 가설 생성 단계의 공유 관측까지 인정한다.
    같은 대상/기간의 공유 관측도 반대 설명 검증에 재사용한다. 결과가 없는 추론은 인정하지 않는다."""
    hid = v.get("id")
    evidence_tools = used | (shared or set())
    for e in v.get("evidence_for") or []:
        if isinstance(e, dict) and not _tool_known(e.get("tool"), evidence_tools):
            e["unverified"] = True
            checks.append(f"{hid}: 근거 도구 '{e.get('tool')}' 가 검증 세션의 도구 호출 기록에 없음")
    for c in v.get("evidence_against_checked") or []:
        if isinstance(c, dict):
            o = str(c.get("outcome") or "").strip().lower()
            c["outcome"] = o if o in OUTCOMES else "unclear"
    counter = [c for c in (v.get("evidence_against_checked") or [])
               if isinstance(c, dict) and not c.get("unverified") and _tool_name(c.get("tool")) in evidence_tools
               and str(c.get("observed") or c.get("result") or "").strip()]
    contra = [c for c in counter if c["outcome"] == "contradicts"]
    holds = [c for c in counter if c["outcome"] == "holds"]
    if v.get("status") == "refuted" and not contra:
        v.update(status="inconclusive", classification="unverified", reason="대안 설명을 배제할 확인된 반대 증거가 없습니다.")
        checks.append(f"{hid}: 배제 근거 없음 → inconclusive")
    support = [e for e in (v.get("evidence_for") or []) if isinstance(e, dict) and not e.get("unverified")
               and str(e.get("observation") or "").strip() and _tool_name(e.get("tool")) in evidence_tools]
    if v.get("status") == "supported" and not support:
        v.update(status="inconclusive", classification="unverified", reason="확인 가능한 실제 조회의 지지 근거가 없습니다.")
        checks.append(f"{hid}: 지지 근거 없음 → inconclusive")
    elif v.get("status") == "supported" and contra:
        v["status"] = "inconclusive"
        v["classification"] = "unverified"
        v["reason"] = (f"[워크플로] 반증 조회에서 모순 신호가 나와 supported 를 inconclusive 로 내림 "
                       f"({contra[0].get('check', '')}). {v.get('reason', '')}")[:600]
        checks.append(f"{hid}: 반증 조회에 contradicts → inconclusive")
    elif v.get("status") == "supported" and not holds:
        v["status"] = "inconclusive"
        v["classification"] = "unverified"
        why = "판단 가능한(holds) 반증 조회가 없어" if counter else "실제 도구로 한 반증 조회가 없어"
        v["reason"] = f"[워크플로] {why} supported 를 inconclusive 로 내림. {v.get('reason', '')}"[:600]
        checks.append(f"{hid}: 반증 조회 없음 → inconclusive" if not counter else f"{hid}: 반증이 모두 unclear → inconclusive")
    return v


MDL_DETAIL_TOOL = "get_mysql_metadata_lock_detail"
_MDL_RE = re.compile(r"(?<![a-z])mdl(?![a-z])|metadata[\s_-]*lock|메타\s*데이터\s*락", re.IGNORECASE)


def _is_mdl_hypothesis(hyp: dict) -> bool:
    if str(hyp.get("case_id") or "").upper() == "MY-TS-004":
        return True
    text = " ".join(str(hyp.get(k) or "") for k in ("causal_key", "statement"))
    return bool(_MDL_RE.search(text))


def _guard_mdl_verification(v: dict, hyp: dict, tools: set[str], checks: list[str]) -> None:
    """MDL 은 data_locks(행 잠금)에 나타나지 않는다. MDL 전용 조회 없이 내린 반증은 반증이 아니다.

    반복 부하에서 보유 트랜잭션은 계속 바뀌므로 '행 잠금 블로커 없음'이나 '지금 보이는 trx 가 늦게 시작'만으로
    MDL 가설을 버리면 정답을 놓친다(MY13 회귀). supported 인데 보유자를 보지 않았으면 공백으로 남긴다."""
    if not _is_mdl_hypothesis(hyp):
        return
    hid = v.get("id")
    if MDL_DETAIL_TOOL in tools:
        return
    if v.get("status") == "refuted":
        v["status"] = "inconclusive"
        v["classification"] = "unverified"
        v["reason"] = (f"[워크플로] MDL 가설을 {MDL_DETAIL_TOOL} 조회 없이 반증해 inconclusive 로 되돌림 "
                       f"(행 잠금 도구는 MDL 을 보지 못함). {v.get('reason', '')}")[:600]
        checks.append(f"{hid}: MDL 가설 반증에 {MDL_DETAIL_TOOL} 미사용 → inconclusive")
    elif v.get("status") == "supported":
        checks.append(f"{hid}: MDL 보유자 미확인 ({MDL_DETAIL_TOOL} 미호출) — 보유 트랜잭션을 특정하지 못함")


# 도구가 설계상 '확정 못 함'·'수집 밖'으로만 답하는 값. 이 값은 가설과 모순인 관측이 아니다.
#  - purge_blocker_determination 은 항상 NOT_DETERMINED (v5 MY09: 이걸로 정답 가설 반증)
#  - get_window_top_sql 의 coverage_gap / 전부 0 (v5 MY12: 이걸로 정답 가설 반증)
_UNINFORMATIVE_RE = re.compile(
    r"NOT_DETERMINED|read_view_observed\s*[=:]\s*false|coverage_gap"
    r"|window_(?:calls|exec_seconds)\s*[=:]\s*0(?:\.0+)?(?![.\d])", re.IGNORECASE)


def _neutralize_uninformative_counters(v: dict, checks: list[str]) -> None:
    """설계상 확정값을 내지 않는 도구 결과를 근거로 한 contradicts 는 unclear 로 바꾼다."""
    hid = v.get("id")
    for c in v.get("evidence_against_checked") or []:
        if not isinstance(c, dict) or str(c.get("outcome") or "").strip().lower() != "contradicts":
            continue
        observed = str(c.get("observed") or c.get("result") or "")
        if _UNINFORMATIVE_RE.search(observed):
            c["outcome"] = "unclear"
            c["neutralized"] = "uninformative_tool_value"
            checks.append(f"{hid}: 반증 '{str(c.get('check', ''))[:60]}' 은 도구가 확정값을 내지 않는 결과"
                          f"(NOT_DETERMINED/coverage_gap/구간 0)라 contradicts → unclear")


_HID_RE = re.compile(r"(?<![A-Za-z0-9])H\d+(?![0-9])")


def _neutralize_cross_checks(v: dict, known: set[str], refuted: set[str], checks: list[str]) -> None:
    """다른 가설을 겨냥한 반증 조회의 contradicts 는, 그 다른 가설이 이미 반증됐으면 이 가설의 모순이 아니다.

    모델이 'H2 가 맞다면 X 가 보여야 하는가'를 H1 아래에 적고, X 가 없다는 뜻(=H2 와 모순)으로 contradicts 를
    붙이면 H1 이 강등된다(PG10 회귀). 겨냥한 가설이 살아 있으면 진짜 모순일 수 있으므로 건드리지 않는다.
    삭제하지 않고 unclear 로 내리므로, 이 가설은 여전히 holds 인 반증 조회가 따로 있어야 supported 로 남는다."""
    hid = v.get("id")
    for c in v.get("evidence_against_checked") or []:
        if not isinstance(c, dict) or str(c.get("outcome") or "").strip().lower() != "contradicts":
            continue
        refs = (set(_HID_RE.findall(f"{c.get('check') or ''} {c.get('if_wrong') or ''}")) & known) - {hid}
        if refs and refs <= refuted:
            names = ", ".join(sorted(refs))
            c["outcome"] = "unclear"
            c["outcome_note"] = f"[워크플로] 이미 반증된 {names} 를 겨냥한 조회라 {hid} 의 모순으로 세지 않음"
            checks.append(f"{hid}: 반증된 {names} 대상 조회의 contradicts → unclear")


def _bind_sources(v: dict, rows: list[dict], checks: list[str]) -> None:
    """Bind a statement to an unambiguous successful call, not certify its interpretation."""
    own_phase = f"verify-{str(v.get('id', '')).lower()}"
    rows = [r for r in rows if _successful(r) and r.get("phase") in (own_phase, "hypothesize")]
    for field in ("evidence_for", "evidence_against_checked"):
        for evidence in v.get(field) or []:
            if not isinstance(evidence, dict):
                continue
            name = _tool_name(evidence.get("tool"))
            candidates = [r for r in rows if _tool_name(r.get("tool")) == name]
            source_id, source_ref = evidence.get("tool_use_id"), evidence.get("result_ref")
            explicit = bool(source_id or source_ref)
            if explicit:
                candidates = [r for r in candidates
                              if (not source_id or r.get("sk") == f"PROGRESS#{source_id}")
                              and (not source_ref or r.get("result_ref") == source_ref)]
            else:
                own = [r for r in candidates if r.get("phase") == own_phase]
                candidates = own or candidates
                # Tool IDs are not always exposed to the model. Exact input can disambiguate
                # a repeated tool without choosing a source by semantic/text similarity.
                if isinstance(evidence.get("source_input"), dict):
                    def same_input(row):
                        raw = row.get("input")
                        try:
                            value = json.loads(raw) if isinstance(raw, str) else raw
                        except (ValueError, TypeError):
                            return False  # truncated previews cannot establish equality
                        return value == evidence["source_input"]
                    candidates = [r for r in candidates if same_input(r)]
            if len(candidates) > 1 and not explicit and all(r.get("phase") == own_phase for r in candidates):
                # 같은 검증 세션에서 같은 도구를 여러 번 성공 호출했고 모델이 ID 를 몰라 특정하지 못한 경우.
                # 도구가 실제로 성공했다는 사실은 확인되므로 근거를 버리지 않고, 어느 호출인지는 후보 목록으로 남긴다.
                # (명시한 ID/ref 가 틀렸거나 다른 세션 호출이면 여전히 미검증)
                evidence.update(tool=name, source_status="same_tool_multiple_calls",
                                candidate_tool_use_ids=[r["sk"].removeprefix("PROGRESS#") for r in candidates][:5],
                                collected_at=max(str(r.get("ended_at") or "") for r in candidates) or None)
                checks.append(f"{v.get('id')}: '{name}' 같은 세션의 여러 성공 호출 중 하나 (호출 특정 안 됨, 근거는 유지)")
                continue
            if len(candidates) != 1:
                evidence["unverified"] = True
                evidence["source_status"] = "missing" if not candidates else "ambiguous"
                checks.append(f"{v.get('id')}: '{name}' 출처가 없거나 여러 호출 중 지정되지 않음")
                continue
            row = candidates[0]
            evidence.update(tool=name, tool_use_id=row["sk"].removeprefix("PROGRESS#"),
                            collected_at=row.get("ended_at"), source_status="explicit" if explicit else "unique_call")
            if row.get("result_ref"):
                evidence["result_ref"] = row["result_ref"]
            # collected_at is the tool completion time, NOT the event onset or metric sample time.


def _collect_verifications(incident_id: str, hyps: dict, submitted: list, rows: list[dict],
                           used: dict[str, set[str]], checks: list[str]) -> list[dict]:
    """검증 세션 출력을 모아 결정론 규칙(출처·반증·MDL)을 적용한 결과. 저장은 하지 않는다."""
    verifications = []
    records = []
    for hid in hyps:
        matches = [r for r in submitted if isinstance(r, dict) and r.get("id") == hid]
        records.append(matches[0] if len(matches) == 1 else {"id": hid, "error": "검증 결과 누락 또는 중복"})
    parsed = []
    for r in records:
        hid = r.get("id")
        v = _extract_json(_harness_text(r.get("output"))) if r.get("output") else None
        if not isinstance(v, dict):
            reason = f"검증 실패: {str(r.get('error') or '출력 계약 위반')[:200]}"
            v = {"id": hid, "status": "inconclusive", "classification": "unverified", "summary": reason,
                 "evidence_for": [], "evidence_against_checked": [], "reason": reason}
            checks.append(f"{hid}: {reason}")
        v["id"] = hid
        if v.get("status") not in ("supported", "refuted", "inconclusive"):
            v["status"] = "inconclusive"
        if r.get("reverified"):
            v["reverified"] = True
            checks.append(f"{hid}: 모든 가설이 반증됐는데 ABNORMAL 점검이 있어 1회 재검증함 (재검증 결과를 사용)")
        elif r.get("reverify_error"):
            checks.append(f"{hid}: 재검증 시도 실패 — 처음 검증 결과를 사용 ({str(r['reverify_error'])[:120]})")
        _bind_sources(v, rows, checks)
        _neutralize_uninformative_counters(v, checks)
        parsed.append(v)
    # 교차 체크 판정용: 각 가설을 원래 규칙대로만 강제했을 때 refuted 로 남는 가설 (사본으로 계산, 기록은 남기지 않음)
    refuted_ids = {str(v["id"]) for v in parsed
                   if _enforce_verification(copy.deepcopy(v), used.get(f"verify-{str(v['id']).lower()}", set()),
                                            [], used.get("hypothesize", set())).get("status") == "refuted"}
    for v in parsed:
        hid = v["id"]
        _neutralize_cross_checks(v, {str(k) for k in hyps}, refuted_ids, checks)
        v = _enforce_verification(v, used.get(f"verify-{str(hid).lower()}", set()), checks, used.get("hypothesize", set()))
        _guard_mdl_verification(v, hyps.get(hid) or {},
                                used.get(f"verify-{str(hid).lower()}", set()) | used.get("hypothesize", set()), checks)
        v["tools_used"] = sorted(used.get(f"verify-{str(hid).lower()}", set()))
        verifications.append(v)
    return verifications


def judge_input(event: dict) -> dict:
    started = time.time()
    incident_id = event["incident_id"]
    hyps = {h["id"]: h for h in event.get("hypotheses") or []}
    rows = _progress_rows(incident_id)
    used = _tools_by_phase(incident_id, rows)
    checks: list[str] = []
    verifications = _collect_verifications(incident_id, hyps, event.get("results") or [], rows, used, checks)
    # Judge selects immutable observations by ID. It need not transcribe the
    # measurements and source metadata, which previously caused copy drift.
    for v in verifications:
        for index, evidence in enumerate(v.get("evidence_for") or [], 1):
            identity = json.dumps(evidence, sort_keys=True, ensure_ascii=False, default=str)
            evidence["observation_id"] = (
                f"{v['id']}-E{index}-{hashlib.sha256(identity.encode()).hexdigest()[:10]}"
            )
    # 반증된 가설은 이미 결론이 났으므로 판정 입력에서 뺀다 (판정 규칙 4: refuted 를 올리지 않음). 리포트용 요약은 남긴다
    active = [v for v in verifications if v.get("status") != "refuted"]
    rejected = [{"id": v["id"], "statement": (hyps.get(v["id"]) or {}).get("statement", ""),
                 "case_id": (hyps.get(v["id"]) or {}).get("case_id"), "reason": str(v.get("reason") or v.get("summary") or "")[:300],
                 "evidence_against_checked": v.get("evidence_against_checked") or []}
                for v in verifications if v.get("status") == "refuted"]
    journal_put(incident_id, "HYPV", {"verifications": verifications, "workflow_checks": checks, "rejected": rejected})
    base = json.loads(event["investigator_message"])
    hc = base.get("health_check", {})
    msg = {"incident_id": incident_id, **language_fields(base.get("language")),
           "target": base["target"], "symptom": base.get("symptom", ""),
           "incident_window": base.get("incident_window"),
           "health_check": {"counts": hc.get("counts"), "results": [x for x in hc.get("results", []) if x.get("status") != "OK"]},
           "context": {k: (event.get("context") or {}).get(k) for k in ("recent_changes", "past_incidents", "gaps")},
           "steering": steering(incident_id),
           "hypotheses": [h for h in hyps.values() if h["id"] in {v["id"] for v in active}],
           "verifications": active,
           "rejected": [{"id": r["id"], "statement": r["statement"]} for r in rejected],
           "workflow_checks": checks, "case_catalog": base.get("case_catalog", [])}
    step_log(incident_id, "verify", started, verified=len(verifications), downgraded=len(checks))
    return {"message": json.dumps(msg, ensure_ascii=False, default=str)}


# ───────────────────────────── 전부 반증 시 1회 재검증 ─────────────────────────────

REVERIFY_BUDGET = 4


def _support_score(v: dict) -> tuple[int, int]:
    """(검증된 지지 근거 수, holds 반증 수). 결정론 규칙을 거친 뒤의 값만 센다."""
    support = sum(1 for e in v.get("evidence_for") or []
                  if isinstance(e, dict) and not e.get("unverified") and str(e.get("observation") or "").strip())
    holds = sum(1 for c in v.get("evidence_against_checked") or []
                if isinstance(c, dict) and c.get("outcome") == "holds")
    return support, holds


def reverify_check(event: dict) -> dict:
    """ABNORMAL 점검이 있는데 모든 가설이 반증되면, 지지 근거가 가장 많은 가설 하나를 같은 검증 세션에서 1회 다시 검증한다.

    증상은 측정됐는데 설명하는 원인이 하나도 없다는 것은 검증 쪽 오류(반복 부하의 순간값 오독 등)이거나 가설 누락이다.
    결과를 바꾸지 않는다: 되살리지 않고 다시 묻기만 하며, 재검증 결과도 같은 결정론 규칙을 거친다.
    지지 근거가 하나도 없거나, 하나라도 반증되지 않은 가설이 있으면 아무것도 하지 않는다(다른 시나리오 동작 그대로)."""
    no = {"reverify": False}
    incident_id = event["incident_id"]
    base = json.loads(event["investigator_message"])
    abnormal = [r for r in (base.get("health_check") or {}).get("results") or [] if r.get("status") == "ABNORMAL"]
    hyps = {h["id"]: h for h in event.get("hypotheses") or []}
    submitted = event.get("results") or []
    if not abnormal or not hyps or any(isinstance(r, dict) and r.get("reverified") for r in submitted):
        return no
    rows = _progress_rows(incident_id)
    used = _tools_by_phase(incident_id, rows)
    verifications = _collect_verifications(incident_id, hyps, submitted, rows, used, [])
    if not verifications or any(v.get("status") != "refuted" for v in verifications):
        return no
    order = {hid: i for i, hid in enumerate(hyps)}
    best = max(verifications, key=lambda v: (*_support_score(v), -order.get(v["id"], 0)))
    if _support_score(best)[0] == 0:
        return no
    hid = best["id"]
    others = [{"id": v["id"], "statement": (hyps.get(v["id"]) or {}).get("statement", ""),
               "reason": str(v.get("reason") or v.get("summary") or "")[:400]}
              for v in verifications if v["id"] != hid]
    contra = [{k: c.get(k) for k in ("check", "if_wrong", "observed", "tool")}
              for c in best.get("evidence_against_checked") or [] if isinstance(c, dict) and c.get("outcome") == "contradicts"]
    message = {**language_fields(base.get("language")), "reverify": {
        "why": "ABNORMAL 점검이 있는데 모든 가설이 반증됐습니다. 측정된 증상을 설명하는 원인이 없다는 뜻이므로 반증 판단을 한 번 더 확인합니다.",
        "abnormal_checks": [{k: r.get(k) for k in ("id", "title", "value", "onset", "threshold")} for r in abnormal],
        "hypothesis": {k: (hyps.get(hid) or {}).get(k) for k in ("id", "statement", "case_id")},
        "your_contradicts": contra,
        "other_rejections": others,
        "budget": REVERIFY_BUDGET,
    }}
    phase = f"verify-{str(hid).lower()}"
    # 같은 검증 세션의 도구 예산(hook TOOLCOUNT#<phase>)에 재검증 몫을 더한다. SET 이라 재시도해도 한 번 몫이다
    table().update_item(Key={"pk": incident_id, "sk": f"TOOLCOUNT#{phase}"},
                        UpdateExpression="SET extra_budget = :b", ExpressionAttributeValues={":b": REVERIFY_BUDGET})
    step_log(incident_id, "reverify", time.time(), hypothesis=hid)
    return {"reverify": True, "id": hid, "session_id": f"{incident_id}-{phase}",
            "message": json.dumps(message, ensure_ascii=False, default=str)}


def reverify_merge(event: dict) -> dict:
    """재검증 출력이 계약을 만족하면 그 가설의 결과를 바꾼다. 아니면 처음 결과를 그대로 둔다."""
    hid = event.get("id")
    results = [dict(r) for r in event.get("results") or [] if isinstance(r, dict)]
    out = event.get("output")
    v = _extract_json(_harness_text(out)) if out else None
    ok = isinstance(v, dict) and v.get("status") in ("supported", "refuted", "inconclusive")
    for r in results:
        if r.get("id") == hid:
            if ok:
                r.update(output=out, reverified=True)
                r.pop("error", None)
            else:
                r["reverify_error"] = "재검증 출력 계약 위반"
    return {"results": results}


# ───────────────────────────── 판정 결과 확인 ─────────────────────────────

def enforce_final(doc: dict, incident_id: str) -> list[str]:
    """판정 결과가 검증 결과와 어긋나는지 확인. 반환: 위반 목록 (비면 통과)."""
    item = table().get_item(Key={"pk": incident_id, "sk": "HYPV"}).get("Item")
    if not item:
        return []      # 이전 방식(단일 조사) 결과는 검사하지 않음
    ver = {v["id"]: v for v in item.get("verifications", [])}
    errors = []
    for h in _walk(doc.get("hypotheses")):
        v = ver.get(h.get("id"))
        if not v and h.get("status") == "supported":
            errors.append(f"{h.get('id')}: 검증하지 않은 원인 후보를 추가함")
        if v and h.get("status") == "supported" and v.get("status") != "supported":
            errors.append(f"{h['id']}: 검증 결과는 {v.get('status')} 인데 supported 로 판정함")
        if v:
            originals = v.get("evidence_for") or []
            canonical = []
            for e in h.get("evidence_for") or []:
                if not isinstance(e, dict):
                    errors.append(f"{h['id']}: 관찰 참조는 객체여야 함")
                    continue
                if "observation_id" in e:
                    # Never fall back to model-authored text for unknown IDs.
                    match = next((x for x in originals if x.get("observation_id")
                                  and x["observation_id"] == e["observation_id"]), None)
                else:
                    # Backward compatibility for runs created before ID selection.
                    match = next((x for x in originals if _tool_name(x.get("tool")) == _tool_name(e.get("tool"))
                                  and x.get("observation") == e.get("observation")), None)
                if match is None:
                    errors.append(f"{h['id']}: 검증 결과에 없는 관찰을 판정에서 추가/변경함")
                elif match not in canonical:
                    canonical.append(dict(match))
            h["evidence_for"] = canonical
            h["evidence_against_checked"] = v.get("evidence_against_checked") or []
    if doc.get("verdict") == "healthy":
        unresolved = [v["id"] for v in ver.values() if v.get("status") == "inconclusive"]
        if unresolved:
            errors.append(f"검증이 끝나지 않은 원인 후보({', '.join(unresolved)})가 있어 healthy 로 확정할 수 없습니다")
        live = [v["id"] for v in ver.values() if v.get("status") == "supported"
                and v.get("classification") in ("root_cause_candidate", "cause")]
        if live:
            errors.append(f"검증에서 원인으로 지지된 가설({', '.join(live)})이 있는데 verdict 가 healthy 입니다. "
                          "Health Check 가 OK 여도 지지된 가설이 측정된 이상(급등 구간 등)을 설명하면 root cause 후보입니다")
    rc = (doc.get("root_cause") or {}).get("hypothesis_id")
    if doc.get("verdict") == "root_cause_found" and rc:
        v = ver.get(rc)
        if not v or v.get("status") != "supported":
            errors.append(f"root cause {rc} 는 검증에서 supported 가 아님")
        else:
            final_root = next((h for h in _walk(doc.get("hypotheses")) if h.get("id") == rc), {})
            tools = {_tool_name(e.get("tool")) for e in final_root.get("evidence_for") or []
                     if isinstance(e, dict) and not e.get("unverified")}
            if len(tools) < 2:
                errors.append(f"root cause {rc} 는 서로 다른 도구의 지지 증거가 2개 미만")
    return errors


def result_view(doc: dict) -> dict:
    """Stable public result model. Internal hypotheses/counters remain available for audit."""
    observations, findings = {}, []
    root_id = (doc.get("root_cause") or {}).get("hypothesis_id")
    for h in _walk(doc.get("hypotheses")):
        if h.get("status") != "supported":
            continue
        ids = []
        for e in h.get("evidence_for") or []:
            if not isinstance(e, dict):
                continue
            identity = json.dumps([e.get("tool"), e.get("tool_use_id"), e.get("result_ref"), e.get("observation")], ensure_ascii=False)
            oid = "O-" + hashlib.sha256(identity.encode()).hexdigest()[:12]
            observations.setdefault(oid, {**e, "id": oid})
            if oid not in ids:
                ids.append(oid)
        findings.append({"id": f"F-{h['id']}", "hypothesis_id": h["id"],
                         "role": "root_cause" if h["id"] == root_id else h.get("role"),
                         "statement": h.get("statement"), "status": h.get("status"), "observation_ids": ids})
    return {"schema_version": 2, "findings": findings, "observations": list(observations.values())}


def merge_rejected(doc: dict, incident_id: str) -> dict:
    """판정 입력에서 뺀 반증된 가설을 결과에 다시 붙인다 (리포트·화면의 '검토한 다른 가설')."""
    item = table().get_item(Key={"pk": incident_id, "sk": "HYPV"}).get("Item") or {}
    have = {h.get("id") for h in _walk(doc.get("hypotheses"))}
    for r in item.get("rejected") or []:
        if r.get("id") not in have:
            doc.setdefault("hypotheses", []).append({**r, "status": "refuted", "role": "rejected", "evidence_for": [],
                                                     "children": [], "merged_from": "verification"})
    return doc


def downgrade(doc: dict, errors: list[str]) -> dict:
    """재요청 후에도 위반이면 결정론으로 data_insufficient 로 내린다 (근거 없는 root cause 를 내보내지 않음)."""
    doc["verdict"] = "data_insufficient"
    doc["root_cause"] = {"hypothesis_id": None, "confidence": "low", "basis": "workflow_downgrade"}
    doc.setdefault("investigation_gaps", []).append({"area": "판정 검증", "reason": "; ".join(errors)[:300]})
    return doc
