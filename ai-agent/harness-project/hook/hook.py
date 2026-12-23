"""
Harness lifecycle hook Lambda (FR-INV-08 도구 예산, FR-INV-11 진행 기록).

세션 ID 규칙: "<incident_id>-<phase>"
  - Step Functions: phase = hypothesize | verify-h<n> (가설별 병렬 검증) | judge | plan | postcheck (조치 후 확인)
                    (investigate 는 이전 단일 조사 방식)
  - 콘솔 후속 질문: phase = ask-<6자리 hex> (질문마다 새 세션)
  before_tool_call : 세션별 도구 호출 수를 원자적으로 센다. 예산을 넘으면 deny → 해당 호출만 건너뛰고 루프는 계속
                     (모델은 결과 대신 거부 사유를 받고 남은 가설을 inconclusive 로 정리한다)
                     도구 입력은 이 이벤트에만 들어오므로 PROGRESS#<toolUseId> 항목을 여기서 만든다 (시작 시각, 입력)
  after_tool_call  : 같은 PROGRESS 항목에 결과 크기·미리보기·오류·종료 시각을 채운다 → 콘솔 타임라인의 도구 카드
                     결과 전체는 S3 journal/<incident_id>/tool/<toolUseId>.json 에 따로 남긴다 (콘솔 요약·원본 보기용).
                     저장 실패는 기록만 하고 조사를 막지 않는다
  after_invocation : 단계별 토큰 사용량 기록
인시던트 세션이 아니면(수동 시험 등) 기록하지 않고 allow 한다.

조사 시간창 강제 (before_tool_call, 조사 단계 hypothesize·verify·investigate 만. ask 는 '지금'을 물을 수 있어 제외)
  시간에 따라 값이 달라지는 도구(WINDOW_TOOLS)는 incident_window(META.window) 를 덮는 명시 구간으로만 부른다.
    - start_time 이 없으면 거부 (도구 기본값 '지금부터 N분'은 이미 끝난 장애를 놓친다)
    - 허용: start_time <= anchor (증상 시각을 포함)  또는  end_time <= window.start (비교용 기준선 구간)
    - 거부: 구간 전체가 anchor 뒤 (원인 구간을 빼고 증상 뒤만 보는 조회)
  query_prometheus 의 instant 쿼리(minutes=0, start_time 없음)는 현재 설정·상태 확인용이라 허용한다.
  거부는 예산을 쓰지 않는다. 거부 사유에 넣어야 할 값을 적어 모델이 바로 다시 부르게 한다.
  META 가 없거나 창이 없으면(이전 인시던트) 검사하지 않는다.
"""

import json
import os
import re
import time
from datetime import datetime, timezone

import boto3

JOURNAL_TABLE = os.environ["JOURNAL_TABLE"]
JOURNAL_BUCKET = os.environ.get("JOURNAL_BUCKET", "")
RESULT_MAX_BYTES = 256 * 1024     # 원본 저장 상한. 넘으면 잘라서 저장하고 truncated 로 표시
USE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
BUDGET = {"investigate": int(os.environ.get("INVESTIGATE_TOOL_BUDGET", "20")), "plan": 0, "judge": 0,
          "hypothesize": int(os.environ.get("HYPOTHESIZE_TOOL_BUDGET", "6")),
          "verify": int(os.environ.get("VERIFY_TOOL_BUDGET", "6")),
          "postcheck": int(os.environ.get("POSTCHECK_TOOL_BUDGET", "4")),
          "ask": int(os.environ.get("ASK_TOOL_BUDGET", "10"))}
SESSION_RE = re.compile(r"^(INC-\d{8}T\d{6}Z-[0-9a-f]{8})-(investigate|plan|hypothesize|judge|verify-h\d{1,2}|postcheck|ask-[0-9a-f]{6})$")
PREVIEW_CHARS = 1500
TTL_DAYS = 90
WINDOW_TOOLS = {"get_database_insight_metrics", "get_top_sql", "get_wait_events", "get_os_metrics",
                "query_prometheus", "get_window_top_sql"}
ENFORCE_PHASES = {"hypothesize", "verify", "investigate"}
_table = boto3.resource("dynamodb").Table(JOURNAL_TABLE)
_s3 = boto3.client("s3")
_windows: dict[str, dict | None] = {}   # incident_id → META.window (Lambda 컨테이너 재사용 동안 캐시)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _ts(value) -> datetime | None:
    if value is None or value == "":
        return None
    s = str(value).strip()
    try:
        if s.isdigit():
            return datetime.fromtimestamp(int(s), tz=timezone.utc)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):   # 범위를 벗어난 epoch 포함
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _window(incident_id: str) -> dict | None:
    if incident_id not in _windows:
        try:
            meta = _table.get_item(Key={"pk": incident_id, "sk": "META"}).get("Item") or {}
            _windows[incident_id] = meta.get("window") or None
        except Exception as e:  # 창을 못 읽으면 조사를 막지 않는다 (검사만 건너뜀)
            print(json.dumps({"warn": "window read failed", "error": type(e).__name__}))
            return None
    return _windows[incident_id]


def window_violation(tool: str, args, window: dict | None) -> str | None:
    """도구 입력이 조사 시간창 규칙을 어기면 거부 사유, 아니면 None."""
    name = tool.split("___", 1)[-1]
    if name not in WINDOW_TOOLS or not window or not window.get("anchor"):
        return None
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    args = args if isinstance(args, dict) else {}
    hint = (f"incident_window 기준으로 start_time 을 지정해 다시 호출하세요: start_time=\"{window.get('start')}\" "
            f"(증상 시각 anchor={window.get('anchor')}, 출처 {window.get('anchor_source')}). "
            f"기준선 비교는 start_time=\"{window.get('baseline_start')}\", end_time=\"{window.get('baseline_end')}\".")
    if name == "query_prometheus" and not args.get("start_time") and not int(args.get("minutes") or 0):
        return None   # instant: 현재 설정·상태 확인
    start = _ts(args.get("start_time"))
    if start is None:
        return "시간 의존 도구를 기본 구간('지금부터 N분')으로 부를 수 없습니다. " + hint
    end = _ts(args.get("end_time")) or datetime.now(timezone.utc)
    anchor, w_start = _ts(window["anchor"]), _ts(window.get("start"))
    if start <= anchor or (w_start and end <= w_start):
        return None
    return f"조회 구간({start:%Y-%m-%dT%H:%M:%SZ}~)이 증상 시각보다 뒤라 원인 구간을 보지 못합니다. " + hint


def _short(v, limit: int = 300) -> str:
    if isinstance(v, dict) and v.get("truncated"):
        v = v.get("preview", "")
    text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def _save_result(incident_id: str, use_id: str, phase: str, ctx: dict, result) -> str | None:
    """도구 결과 전체를 S3 에 저장하고 키를 돌려준다. 저장하지 못하면 None (조사는 계속)."""
    if not JOURNAL_BUCKET or not USE_ID_RE.match(use_id):
        return None
    body = json.dumps(result, ensure_ascii=False, default=str)
    data = body.encode("utf-8")
    truncated = len(data) > RESULT_MAX_BYTES
    if truncated:
        data = data[:RESULT_MAX_BYTES]
    rec = {"tool": str(ctx.get("toolName", ""))[:120], "phase": phase, "input": ctx.get("toolInput"),
           "saved_at": _now(), "bytes": len(body.encode("utf-8")), "truncated": truncated,
           # 잘린 경우 JSON 이 깨지므로 문자열로 둔다
           "result": data.decode("utf-8", "ignore") if truncated else result}
    key = f"journal/{incident_id}/tool/{use_id}.json"
    try:
        _s3.put_object(Bucket=JOURNAL_BUCKET, Key=key, ContentType="application/json", ServerSideEncryption="AES256",
                       Body=json.dumps(rec, ensure_ascii=False, default=str).encode("utf-8"))
        return key
    except Exception as e:  # 원본 저장은 부가 기능이라 실패해도 진행 기록은 남긴다
        print(json.dumps({"warn": "result save failed", "key": key, "error": type(e).__name__}))
        return None


def lambda_handler(event: dict, _context) -> dict:
    m = SESSION_RE.match(str(event.get("sessionId", "")))
    if not m:
        return {"decision": "allow"}
    incident_id, phase = m.groups()
    budget_key = phase.split("-")[0]           # ask-<id> → ask, verify-h1 → verify (예산), 카운터는 세션별
    ctx = event.get("context") or {}
    use_id = str(ctx.get("toolUseId", ""))[:64] or _now()
    progress_key = {"pk": incident_id, "sk": f"PROGRESS#{use_id}"}
    kind = event.get("event")
    ttl = int(time.time()) + TTL_DAYS * 86400

    if kind == "before_tool_call":
        tool = str(ctx.get("toolName", ""))
        # 조사 단계만 강제한다. 콘솔 후속 질문(ask)은 사람이 '지금'을 물을 수 있어 기본값 안내만 한다
        why = (window_violation(tool, ctx.get("toolInput"), _window(incident_id))
               if budget_key in ENFORCE_PHASES and tool.split("___", 1)[-1] in WINDOW_TOOLS else None)
        if why:   # 예산을 세지 않는다. 진행 기록만 남긴다
            _table.put_item(Item={**progress_key, "phase": phase, "tool": tool[:120],
                                  "input": _short(ctx.get("toolInput"), 600), "started_at": _now(),
                                  "status": "denied", "error": why[:300], "ttl": ttl})
            return {"decision": "deny", "reason": why}
        resp = _table.update_item(
            Key={"pk": incident_id, "sk": f"TOOLCOUNT#{phase}"},
            UpdateExpression="ADD calls :one SET #t = if_not_exists(#t, :ttl)",
            ExpressionAttributeNames={"#t": "ttl"},
            ExpressionAttributeValues={":one": 1, ":ttl": ttl}, ReturnValues="ALL_NEW")
        n = int(resp["Attributes"]["calls"])
        # extra_budget: 워크플로가 같은 세션에 1회 재검증을 요청할 때만 넣는다 (reasoning.reverify_check)
        budget = BUDGET[budget_key] + int(resp["Attributes"].get("extra_budget") or 0)
        denied = n > budget
        _table.put_item(Item={**progress_key, "phase": phase, "tool": str(ctx.get("toolName", ""))[:120],
                              "input": _short(ctx.get("toolInput"), 600), "started_at": _now(), "seq": n,
                              "status": "denied" if denied else "running", "ttl": ttl})
        if denied:
            return {"decision": "deny",
                    "reason": f"도구 호출 예산({budget}회)을 넘었습니다. 더 조회하지 말고 지금까지의 증거로 결론을 내리고, "
                              "확인하지 못한 가설은 inconclusive 로, 이유는 investigation_gaps 에 적으세요."}
        return {"decision": "allow"}

    if kind == "after_tool_call":
        result = ctx.get("toolResult")
        text = _short(result, 20000) if result is not None else ""
        ref = _save_result(incident_id, use_id, phase, ctx, result) if result is not None else None
        _table.update_item(
            Key=progress_key,
            # 예약어 충돌을 피하려고 모든 속성 이름을 자리표시자로 쓴다
            UpdateExpression="SET #ph = :p, #tool = :t, #end = :e, #rc = :n, #rp = :r, #he = :he, #s = :s, "
                             "#ttl = if_not_exists(#ttl, :ttl)" + (", #err = :err" if ctx.get("error") else "")
                             + (", #ref = :ref" if ref else ""),
            ExpressionAttributeNames={"#ph": "phase", "#tool": "tool", "#end": "ended_at", "#rc": "result_chars",
                                      "#rp": "result_preview", "#he": "result_has_error", "#s": "status",
                                      "#ttl": "ttl", **({"#err": "error"} if ctx.get("error") else {}),
                                      **({"#ref": "result_ref"} if ref else {})},
            ExpressionAttributeValues={
                ":p": phase, ":t": str(ctx.get("toolName", ""))[:120], ":e": _now(),
                ":n": len(json.dumps(result, ensure_ascii=False, default=str)) if result is not None else 0,
                ":r": text[:PREVIEW_CHARS], ":he": '"error"' in text[:4000],
                ":s": "error" if ctx.get("error") else "done", ":ttl": ttl,
                **({":err": _short(ctx.get("error"), 300)} if ctx.get("error") else {}),
                **({":ref": ref} if ref else {})})
        return {"decision": "allow"}

    if kind == "after_invocation":
        usage = ctx.get("usage") or {}
        _table.put_item(Item={"pk": incident_id, "sk": f"USAGE#{phase}#{_now()}", "phase": phase,
                              "stop_reason": str(ctx.get("stopReason", "")),
                              "input_tokens": int(usage.get("inputTokens", 0)),
                              "output_tokens": int(usage.get("outputTokens", 0)), "ttl": ttl})
    return {"decision": "allow"}
