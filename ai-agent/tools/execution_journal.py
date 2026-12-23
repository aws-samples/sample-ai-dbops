"""
execution_journal.py — AI 조치 실행 단계 저널 (기록된 경계에서만 상태를 남긴다)

중앙 콘솔 'AI 실행' 화면이 보여 줄 상태(analyzing/executing/verifying/completed/failed)는
**실제로 그 경계를 지난 기록**에서만 나온다. 승인 레코드 소비만으로 '실행 중/완료'를
추론하지 않는다(승인 소비는 게이트 통과 증거일 뿐 결과 증거가 아니다).

기록 경계 (현재 실제로 코드가 지나는 지점):
  analyzing  — security/action_guard.bind_target (사건 대상 결속 = 진단 시작)
  authorized — security/action_guard.require_action_allowed 통과 (게이트·승인 통과, 아직 실행 아님)
  executing  — 실제 커넥션/cursor.execute 경계. **현재 코드에는 이 경계 훅이 없다.**
               따라서 저널은 '실행 중'을 주장하지 않고 authorized 로 남긴다.
  blocked    — 조치 도구가 GuardError 로 BLOCKED 결과를 반환할 때 (journal_action)
  completed  — 조치 도구가 성공 결과를 반환할 때 (journal_action)
  skipped    — 조치 도구가 '미실행 확정' 결과를 반환할 때 (journal_action)
  failed     — 조치 도구가 오류 결과/예외로 끝날 때 (journal_action)
  verifying  — tools/baseline_verify.compare_baselines (사후 검증 비교 수행)

싱크: 기존 구조화 로깅과 동일한 CloudWatch Logs (신규 테이블 없음).
  기본 로그 그룹 /aiops/action-executions (AIOPS_EXECUTION_JOURNAL_LOG_GROUP 로 변경).

안전 규칙:
  - import 시 부작용 없음. boto3 클라이언트를 모듈 로드 시점에 만들지 않는다.
  - 기본 비활성(AIOPS_EXECUTION_JOURNAL_ENABLED 가 true 일 때만 기록). 비활성이면 완전 무동작.
  - 기록 실패는 조용히 무시한다. 저널은 관측용이며, 조치 허용/차단 판단에 절대 개입하지 않는다.
  - 읽기 API 는 클라이언트를 '주입'받는다. 주입이 없으면 성공이 아니라 unavailable 을 돌려준다.
  - 실행 식별자는 (대상·액션·파라미터 해시) 만으로는 사건이 반복되면 충돌한다. 그래서
    게이트 통과마다 호출 단위 invocation id 를 ContextVar 에 올리고 식별자에 포함한다.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

#: 콘솔 계약상 알려진 단계 + 게이트 거부/미실행.
STAGES = ("received", "analyzing", "awaiting_approval", "authorized", "executing", "verifying",
          "completed", "failed", "blocked", "skipped")

#: 터미널 단계(이후 이벤트가 더 과거 타임스탬프로 와도 뒤집지 않는다).
TERMINAL_STAGES = ("completed", "failed", "blocked", "skipped")

ENABLED_ENV = "AIOPS_EXECUTION_JOURNAL_ENABLED"
LOG_GROUP_ENV = "AIOPS_EXECUTION_JOURNAL_LOG_GROUP"
DEFAULT_LOG_GROUP = "/aiops/action-executions"

#: 저널 이벤트 식별용 마커(로그 그룹을 공유해도 다른 로그와 섞이지 않게).
EVENT_MARKER = "aiops_execution_journal"
EVENT_VERSION = 1

_TRUE_TOKENS = ("1", "true", "yes", "on")
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.:#@\-]")


def _now_iso(at: Any = None) -> str:
    if isinstance(at, str) and at:
        return at
    if isinstance(at, datetime):
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).isoformat()
    return datetime.now(timezone.utc).isoformat()


def _sanitize(value: Any, limit: int = 120) -> str:
    return _SAFE_ID.sub("_", str(value or ""))[:limit]


def _text(value: Any, limit: int = 600) -> str:
    return str(value or "")[:limit]


#: 호출(사건) 단위 식별자. 같은 대상·액션이 반복돼도 실행 단위가 섞이지 않게 한다.
_INVOCATION: contextvars.ContextVar[str] = contextvars.ContextVar(
    "aiops_execution_invocation", default="")


def new_invocation_id() -> str:
    return uuid.uuid4().hex[:12]


def begin_invocation(invocation_id: Any = "") -> str:
    """게이트 통과 시점에 호출 단위 식별자를 올린다(이후 단계가 이어서 사용)."""
    inv = _sanitize(invocation_id, 32) or new_invocation_id()
    _INVOCATION.set(inv)
    return inv


def current_invocation() -> str:
    try:
        return _INVOCATION.get("") or ""
    except LookupError:
        return ""


def reset_invocation() -> None:
    _INVOCATION.set("")


def execution_id(target: Any, action: Any, params_hash: Any = "",
                 invocation: Any = "") -> str:
    """조치 단위 실행 식별자 — 대상·액션·파라미터 해시 + 호출 단위 invocation id.

    invocation 이 비어 있고 ContextVar 도 비어 있으면 'noinv' 로 남는다(반복 사건이
    한 묶음으로 보일 수 있다는 사실을 숨기지 않는다).
    """
    inv = _sanitize(invocation, 32) or current_invocation()
    return "#".join([_sanitize(target, 80) or "unknown",
                     _sanitize(str(action).upper(), 60) or "UNKNOWN",
                     _sanitize(params_hash, 32)[:12] or "nohash",
                     inv or "noinv"])


def investigation_id(target: Any, incident_id: Any = "") -> str:
    """진단(분석) 단위 식별자 — 조치 전 단계라 액션이 없다."""
    return "#".join([_sanitize(target, 80) or "unknown", "investigation",
                     _sanitize(incident_id, 40) or "nocase"])


def build_event(stage: str, *, target: Any = "", engine: Any = "", action: Any = "",
                params_hash: Any = "", summary: Any = "", decision: Any = "",
                outcome: Any = "", incident_id: Any = "", evidence: Any = None,
                actions: Any = None, exec_id: str = "", at: Any = None,
                source: str = "ai-agent", invocation_id: Any = "") -> dict:
    """저널 이벤트(직렬화 가능한 순수 dict). 알 수 없는 단계는 ValueError."""
    stage_n = str(stage or "").strip().lower()
    if stage_n not in STAGES:
        raise ValueError(f"알 수 없는 단계입니다: {stage!r}")
    inv = _sanitize(invocation_id, 32) or current_invocation()
    if not exec_id:
        exec_id = (investigation_id(target, incident_id) if stage_n == "analyzing" and not action
                   else execution_id(target, action, params_hash, invocation=inv))
    ev = evidence if isinstance(evidence, list) else ([] if evidence is None else [evidence])
    ac = actions if isinstance(actions, list) else ([] if actions is None else [actions])
    return {
        "marker": EVENT_MARKER,
        "version": EVENT_VERSION,
        "stage": stage_n,
        "execution_id": exec_id,
        "target": _text(target, 200),
        "engine": _text(engine, 40),
        "action": _text(str(action).upper() if action else "", 80),
        "params_hash": _text(params_hash, 64),
        "incident_id": _text(incident_id, 80),
        "invocation_id": _text(inv, 32),
        "decision": _text(decision, 40),
        "outcome": _text(outcome, 40),
        "summary": _text(summary),
        "evidence": [_text(x, 300) for x in ev][:20],
        "actions": [_text(x, 80) for x in ac][:20],
        "at": _now_iso(at),
        "source": _text(source, 40),
    }


class JournalWriter:
    """CloudWatch Logs 로 저널 이벤트를 기록한다. 클라이언트는 주입받는다."""

    def __init__(self, client: Any = None, log_group: str = DEFAULT_LOG_GROUP,
                 enabled: bool = True, stream_prefix: str = "ai-agent"):
        self.client = client
        self.log_group = log_group or DEFAULT_LOG_GROUP
        self.enabled = bool(enabled)
        self.stream_prefix = stream_prefix
        self._streams: set[str] = set()

    def stream_name(self, at: Any = None) -> str:
        day = _now_iso(at)[:10]
        return f"{self.stream_prefix}/{day}"

    def record(self, event: dict) -> dict:
        """이벤트 1건 기록. 예외를 던지지 않는다(저널은 조치 판단에 개입하지 않는다)."""
        if not self.enabled:
            return {"recorded": False, "reason": "disabled"}
        if self.client is None:
            return {"recorded": False, "reason": "no_client"}
        stream = self.stream_name(event.get("at"))
        payload = json.dumps(event, ensure_ascii=False, default=str)
        ts = int(time.time() * 1000)
        try:
            if stream not in self._streams:
                try:
                    self.client.create_log_stream(logGroupName=self.log_group,
                                                  logStreamName=stream)
                except Exception:
                    pass   # 이미 존재/권한 — put 결과로 판정
                self._streams.add(stream)
            self.client.put_log_events(logGroupName=self.log_group, logStreamName=stream,
                                       logEvents=[{"timestamp": ts, "message": payload}])
            return {"recorded": True, "log_group": self.log_group, "log_stream": stream,
                    "execution_id": event.get("execution_id"), "stage": event.get("stage")}
        except Exception as exc:
            return {"recorded": False, "reason": f"error:{type(exc).__name__}"}


def journal_enabled(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(ENABLED_ENV, "")).strip().lower() in _TRUE_TOKENS


def log_group_name(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    return (env.get(LOG_GROUP_ENV) or "").strip() or DEFAULT_LOG_GROUP


def writer_from_env(env: dict | None = None, client: Any = None,
                    client_factory: Callable[[], Any] | None = None) -> JournalWriter | None:
    """활성화됐을 때만 writer 를 만든다. 비활성이면 None(네트워크/클라이언트 생성 없음)."""
    env = os.environ if env is None else env
    if not journal_enabled(env):
        return None
    if client is None:
        if client_factory is None:
            def client_factory():   # 지연 import — 비활성 경로에서는 절대 실행되지 않는다.
                import boto3
                return boto3.client("logs", region_name=env.get("AWS_REGION") or None)
        try:
            client = client_factory()
        except Exception:
            return None
    return JournalWriter(client=client, log_group=log_group_name(env), enabled=True)


def record(stage: str, *, env: dict | None = None, writer: Any = None, **kwargs: Any) -> dict:
    """최선 노력 기록(런타임 훅 전용). 비활성/실패 시 조용히 무동작."""
    try:
        w = writer if writer is not None else writer_from_env(env=env)
        if w is None:
            return {"recorded": False, "reason": "disabled"}
        return w.record(build_event(stage, **kwargs))
    except Exception as exc:   # 저널 문제로 조치 경로가 깨지지 않게 한다.
        return {"recorded": False, "reason": f"error:{type(exc).__name__}"}


# ─────────────────────────────────────────────────────────────────────────────
# 조치 도구 결과 → 단계 (추론이 아니라 '도구가 반환한 결과' 기록)
# ─────────────────────────────────────────────────────────────────────────────
_RESULT_STAGE = {
    "success": ("completed", ""),
    "ok": ("completed", ""),
    "completed": ("completed", ""),
    "warning": ("completed", "warning"),
    "skipped": ("skipped", "not_executed"),
    "blocked": ("blocked", ""),
    "error": ("failed", ""),
    "failed": ("failed", ""),
    "requires_approval": ("awaiting_approval", ""),
}


def classify_result(result: Any) -> tuple[str, str]:
    """도구 결과 dict → (stage, outcome). 해석 불가면 ('unknown' 아님) None 처리용 ("", "")."""
    if not isinstance(result, dict):
        return ("", "")
    status = str(result.get("status") or "").strip().lower()
    return _RESULT_STAGE.get(status, ("", ""))


def journal_action(engine: str, fallback_action: str = ""):
    """조치 @tool 함수의 '결과 경계'를 저널에 남기는 데코레이터.

    액션·대상·파라미터 해시는 추론하지 않고, 같은 호출에서 action_guard 가 실제로 통과시킨
    게이트(last_gate)에서 가져온다. 게이트가 없으면(= 차단되어 조치가 없었던 경우)
    도구 결과의 guard_code 로 blocked 만 남긴다.
    """
    def decorator(fn):
        def wrapper(*args, **kwargs):
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                _record_outcome(engine, fallback_action, "failed",
                                outcome=type(exc).__name__,
                                summary=f"{fn.__name__} 실행 중 예외로 종료")
                raise
            stage, outcome = classify_result(result)
            if stage:
                _record_outcome(engine, fallback_action, stage, outcome=outcome,
                                summary=_result_summary(result), result=result)
            return result
        wrapper.__name__ = getattr(fn, "__name__", "wrapped")
        wrapper.__doc__ = getattr(fn, "__doc__", None)
        wrapper.__wrapped__ = fn
        return wrapper
    return decorator


def _result_summary(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    for key in ("message", "reason", "error_message", "note"):
        if result.get(key):
            return _text(result[key], 400)
    return _text(result.get("action") or "", 400)


def _record_outcome(engine: str, fallback_action: str, stage: str, outcome: str = "",
                    summary: str = "", result: Any = None) -> None:
    gate = _last_gate()
    action = (gate or {}).get("action") or fallback_action
    if not action and isinstance(result, dict):
        action = result.get("action") or ""
    record(stage,
           invocation_id=(gate or {}).get("invocation_id", ""),
           target=(gate or {}).get("db_identifier", ""),
           engine=engine,
           action=action,
           params_hash=(gate or {}).get("params_hash", ""),
           decision=(gate or {}).get("decision", ""),
           outcome=outcome,
           summary=summary,
           actions=[action] if action else None,
           evidence=([f"guard_code:{result.get('guard_code')}"]
                     if isinstance(result, dict) and result.get("guard_code") else None))


def _last_gate() -> dict | None:
    """같은 호출에서 action_guard 가 통과시킨 게이트(있으면). 없으면 None."""
    try:
        from security.action_guard import last_gate
    except Exception:
        return None
    try:
        return last_gate()
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 읽기 API (클라이언트 주입 — 주입 없으면 unavailable, 성공으로 위장하지 않는다)
# ─────────────────────────────────────────────────────────────────────────────
#: 시간 경계 없이 filter_log_events 를 호출하면 **가장 오래된** 로그가 먼저 와서
#: 이미 끝난 과거 실행이 '최신'처럼 보인다. 그래서 기본 조회 창을 강제한다.
DEFAULT_WINDOW_MINUTES = 180


def read_events(client: Any = None, log_group: str = DEFAULT_LOG_GROUP,
                start_ms: int | None = None, end_ms: int | None = None,
                limit: int = 200, window_minutes: int = DEFAULT_WINDOW_MINUTES,
                now_ms: int | None = None) -> dict:
    """CloudWatch Logs 에서 저널 이벤트를 읽는다(기본: 최근 window_minutes 창).

    Returns: {"status": "ok"|"unavailable", "events": [...], "error": str|None,
              "log_group": str, "scanned": int, "truncated": bool, "window": {...}}
    """
    if client is None:
        return {"status": "unavailable", "events": [], "error": None,
                "reason": "no_client_injected", "log_group": log_group, "scanned": 0,
                "truncated": False, "window": None}
    capped = max(1, min(int(limit), 1000))
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    window = max(1, int(window_minutes)) * 60_000
    start = int(start_ms) if start_ms is not None else now - window
    kwargs: dict[str, Any] = {"logGroupName": log_group, "limit": capped, "startTime": start}
    if end_ms is not None:
        kwargs["endTime"] = int(end_ms)
    window_meta = {"start_ms": start, "end_ms": (int(end_ms) if end_ms is not None else None),
                   "window_minutes": (None if start_ms is not None else max(1, int(window_minutes))),
                   "explicit_start": start_ms is not None}
    try:
        resp = client.filter_log_events(**kwargs) or {}
    except Exception as exc:
        return {"status": "unavailable", "events": [], "error": type(exc).__name__,
                "reason": "read_failed", "log_group": log_group, "scanned": 0,
                "truncated": False, "window": window_meta}
    raw = resp.get("events") or []
    events: list[dict] = []
    for item in raw:
        msg = item.get("message") if isinstance(item, dict) else None
        if not msg:
            continue
        try:
            doc = json.loads(msg)
        except (ValueError, TypeError):
            continue
        if isinstance(doc, dict) and doc.get("marker") == EVENT_MARKER \
                and doc.get("stage") in STAGES:
            events.append(doc)
    truncated = bool(resp.get("nextToken")) or len(raw) >= capped
    return {"status": "ok", "events": events, "error": None,
            "log_group": log_group, "scanned": len(raw), "limit": capped,
            "truncated": truncated, "window": window_meta,
            "partial_reason": ("limit_or_next_token" if truncated else None)}


def executions_from_events(events: Any, limit: int = 50) -> list[dict]:
    """저널 이벤트를 실행 단위로 묶는다(콘솔 executions.items 형태).

    상태는 기록된 마지막 단계 그대로다. 비어 있으면 빈 목록이며, 없는 단계를 만들지 않는다.
    """
    grouped: dict[str, dict] = {}
    for ev in events or []:
        if not isinstance(ev, dict) or ev.get("stage") not in STAGES:
            continue
        key = str(ev.get("execution_id") or "")
        if not key:
            continue
        item = grouped.get(key)
        at = str(ev.get("at") or "")
        if item is None:
            item = {
                "id": key, "target": ev.get("target", ""), "engine": ev.get("engine", ""),
                "status": ev.get("stage"), "started_at": at, "updated_at": at,
                "summary": ev.get("summary", ""), "evidence": [], "actions": [],
                "links": [], "stage_history": [], "status_source": "execution_journal",
                "outcome": ev.get("outcome", ""),
            }
            grouped[key] = item
        item["stage_history"].append({"stage": ev.get("stage"), "at": at,
                                      "decision": ev.get("decision", ""),
                                      "outcome": ev.get("outcome", "")})
        if at and at < item["started_at"]:
            item["started_at"] = at
        newer = (not item["updated_at"]) or (at >= item["updated_at"])
        strictly_newer = (not item["updated_at"]) or (at > item["updated_at"])
        # 같은/과거 시각의 비터미널 이벤트는 터미널을 뒤집지 못한다. 다만 터미널 이후
        # **더 늦은** 비터미널 이벤트(= 같은 식별자로 새 실행이 돌기 시작)는 반영한다.
        terminal_locked = (item["status"] in TERMINAL_STAGES
                           and ev["stage"] not in TERMINAL_STAGES
                           and not strictly_newer)
        if (item["status"] in TERMINAL_STAGES and ev["stage"] not in TERMINAL_STAGES
                and strictly_newer):
            item["terminal_reopened"] = True
        if newer and not terminal_locked:
            item["status"] = ev.get("stage")
            item["updated_at"] = at
            item["outcome"] = ev.get("outcome", "")
            if ev.get("summary"):
                item["summary"] = ev["summary"]
        for action in ev.get("actions") or ([ev["action"]] if ev.get("action") else []):
            if action and action not in item["actions"]:
                item["actions"].append(action)
        for detail in ev.get("evidence") or []:
            entry = {"stage": ev.get("stage"), "at": at, "detail": detail}
            if entry not in item["evidence"]:
                item["evidence"].append(entry)
        if ev.get("invocation_id"):
            item.setdefault("invocation_id", ev["invocation_id"])
        if ev.get("params_hash"):
            item.setdefault("params_hash", ev["params_hash"])
        if ev.get("engine") and not item["engine"]:
            item["engine"] = ev["engine"]
    items = sorted(grouped.values(), key=lambda x: x.get("updated_at") or "", reverse=True)
    for item in items:
        item["stage_history"] = sorted(item["stage_history"], key=lambda x: x.get("at") or "")
    return items[:max(1, int(limit))]


def record_verification(instance: Any, engine: Any, summary: Any = "",
                        evidence: Any = None, action: Any = "", params_hash: Any = "",
                        env: dict | None = None, writer: Any = None) -> dict:
    """사후 검증(compare_baselines) 경계 기록. 조치 식별자는 게이트에서 가져온다."""
    gate = _last_gate() or {}
    return record("verifying", env=env, writer=writer,
                  invocation_id=gate.get("invocation_id", ""),
                  target=instance or gate.get("db_identifier", ""), engine=engine,
                  action=action or gate.get("action", ""),
                  params_hash=params_hash or gate.get("params_hash", ""),
                  summary=summary, evidence=evidence)


__all__ = [
    "STAGES", "TERMINAL_STAGES", "ENABLED_ENV", "LOG_GROUP_ENV", "DEFAULT_LOG_GROUP",
    "EVENT_MARKER", "EVENT_VERSION", "JournalWriter",
    "DEFAULT_WINDOW_MINUTES",
    "execution_id", "investigation_id", "build_event", "classify_result",
    "begin_invocation", "current_invocation", "reset_invocation", "new_invocation_id",
    "journal_enabled", "log_group_name", "writer_from_env", "record",
    "journal_action", "read_events", "executions_from_events", "record_verification",
]
