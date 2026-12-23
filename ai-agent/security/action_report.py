"""
action_report.py — 자동 조치 사후 상세 리포트 (로컬 durable, fail-closed)

요구: 정책이 '자동 조치 + 사후 리포트'를 허용한 액션은 리포트 경로가 실제로 쓰일 때만 실행된다.

흐름 (action_guard.require_action_allowed → 조치 도구 → 결과):
  1) 게이트가 AUTO 로 통과시키기 '직전'에 open_report() 가 정책 결정(base/overlay/OPERATION_MODE)·대상·
     파라미터 해시를 담은 리포트 파일(status=authorized)을 fsync + 원자적 rename 으로 기록한다.
     기록할 수 없으면 GuardError(POST_REPORT_UNAVAILABLE) — 조치는 실행되지 않는다(fail-closed).
     (승인 경로는 승인 소비가 이미 사람 통제이므로 best-effort 로 열고, 실패해도 기존 동작을 막지 않는다.)
  2) 조치 도구 래퍼(post_action_report)가 실행기 결과·검증 정보를 complete_report() 로 같은 파일에 확정한다.
     확정 기록에 실패하면 결과에 post_report.complete=false / report_incomplete=true 를 붙인다
     (이미 일어난 조치를 성공/무보고로 위장하지 않는다). 프로세스가 중간에 죽으면 status=authorized 로 남아
     list_incomplete() 에서 '미완료'로 보인다.
  3) 원격: execution_journal(CloudWatch, 선택·기본 비활성)에 best-effort 로 동일 단계를 남긴다.
     로컬 파일이 필수 경로이고 원격은 보조다. SNS/이메일 전송은 이 모듈에 연결돼 있지 않다.

검증(verification): 실행기가 'verification' 필드를 돌려주지 않으면 performed=false 로 명시한다.
EXECUTED(실행됨) 는 RESOLVED(해결됨) 가 아니다 — 이 리포트는 해결을 주장하지 않는다.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any

REPORT_DIR_ENV = "AIOPS_ACTION_REPORT_DIR"
SCHEMA = "aiops.action_report/v1"
#: Optional best-effort copy of a closed report to s3://bucket/prefix/<report_id>.json so that a
#: console on another host can read it. Unset (default) = no copy and no AWS call.
S3_MIRROR_ENV = "AIOPS_ACTION_REPORT_S3"
_S3_URI = re.compile(r"^s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/((?:[A-Za-z0-9._=@-]+/)*)$")
_SECRET_KEY = re.compile(r"(secret|password|passwd|token|credential|api[_-]?key)", re.I)
_RESULT_STATUS = {
    "success": "executed", "ok": "executed", "completed": "executed", "warning": "executed",
    "skipped": "skipped", "blocked": "blocked", "error": "failed", "failed": "failed",
    "requires_approval": "awaiting_approval",
}


class ReportSinkError(RuntimeError):
    """리포트를 durable 하게 기록할 수 없다."""


def report_dir() -> str:
    d = (os.environ.get(REPORT_DIR_ENV) or "").strip()
    if d:
        return d
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "action-reports")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


_TEXT_SECRET = [
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|credential|authorization)\b(\s*[=:]\s*)\S+"), r"\1\2<redacted>"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer <redacted>"),
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "<redacted-aws-key>"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1<redacted>@"),
]


def _mask_text(text: str) -> str:
    for pat, rep in _TEXT_SECRET:
        text = pat.sub(rep, text)
    return text


def _redact(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "<depth-limit>"
    if isinstance(value, dict):
        return {str(k)[:80]: ("<redacted>" if _SECRET_KEY.search(str(k)) else _redact(v, depth + 1))
                for k, v in list(value.items())[:50]}
    if isinstance(value, (list, tuple)):
        return [_redact(v, depth + 1) for v in list(value)[:50]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _mask_text(str(value))[:300]


def _path(report_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", str(report_id or "")):
        raise ReportSinkError("올바르지 않은 report_id")
    return os.path.join(report_dir(), f"{report_id}.json")


def _atomic_write(path: str, doc: dict) -> None:
    """같은 디렉터리에 임시 파일 → flush+fsync → os.replace. 부분 기록 파일을 남기지 않는다."""
    directory = os.path.dirname(path)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        os.makedirs(directory, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2, sort_keys=True, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ReportSinkError(f"{type(exc).__name__}: {exc}") from exc


def open_report(*, engine: str, action: str, db_identifier: str, params_hash: str, params: dict | None,
                decision: str, base_decision: str, overlay: dict | None, operation_mode: str,
                approval_id: str = "") -> str:
    """실행 전 리포트(status=authorized) 기록. 실패하면 ReportSinkError."""
    report_id = uuid.uuid4().hex
    doc = {
        "schema": SCHEMA, "report_id": report_id, "status": "authorized", "complete": False,
        "opened_at": _now(), "engine": engine, "action": action, "target": db_identifier,
        "params_hash": params_hash, "params": _redact(params or {}),
        "policy": {"decision": decision, "base_decision": base_decision,
                   "overlay": _redact(overlay or {}), "operation_mode": operation_mode,
                   "approval_used": bool(approval_id),
                   "approval_ref": (hashlib.sha256(approval_id.encode()).hexdigest()[:12] if approval_id else None)},
        "result": None,
        "verification": {"performed": False, "reason": "실행 전"},
        "notes": ["EXECUTED 는 RESOLVED 가 아닙니다. 해결 여부는 별도 사후 검증이 판정합니다."],
    }
    _atomic_write(_path(report_id), doc)
    return report_id


def read_report(report_id: str) -> dict | None:
    try:
        with open(_path(report_id), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, ReportSinkError):
        return None


def classify(result: Any) -> str:
    if not isinstance(result, dict):
        return "unknown"
    return _RESULT_STATUS.get(str(result.get("status") or "").strip().lower(), "unknown")


def mirror_s3(doc: dict, uri: str | None = None, client=None) -> str:
    """Copy a report to the configured S3 prefix. Never raises; the local file stays authoritative."""
    uri = (os.environ.get(S3_MIRROR_ENV) if uri is None else uri) or ""
    uri = uri.strip()
    if not uri:
        return "disabled"
    match = _S3_URI.fullmatch(uri)
    if not match:
        return "invalid_uri"
    try:
        if client is None:
            import boto3
            client = boto3.client("s3")
        client.put_object(Bucket=match.group(1), Key=f"{match.group(2)}{doc['report_id']}.json",
                          Body=json.dumps(doc, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8"),
                          ContentType="application/json", ServerSideEncryption="AES256")
        return "mirrored"
    except Exception as exc:
        return f"failed:{type(exc).__name__}"


def complete_report(report_id: str, result: Any = None, *, error: str = "") -> dict:
    """리포트 확정. 항상 dict 를 돌려주며(예외 없음) 실패 시 complete=False."""
    try:
        doc = read_report(report_id)
        if doc is None:
            return {"report_id": report_id, "complete": False, "status": "authorized",
                    "reason": "report_unreadable"}
        status = "failed" if error else classify(result)
        verification = {"performed": False,
                        "reason": "실행기가 사후 검증 결과를 반환하지 않았습니다(EXECUTED≠RESOLVED)."}
        if isinstance(result, dict) and isinstance(result.get("verification"), dict):
            _v = _redact(result["verification"])
            # performed 는 실행기가 명시적으로 True 를 준 경우에만 True (dict 존재만으로 보장하지 않음)
            verification = {**_v, "performed": result["verification"].get("performed") is True}
            if not verification["performed"]:
                verification.setdefault("reason", "실행기가 performed=true 를 명시하지 않음(미확인)")
        summary = _redact({k: v for k, v in result.items() if k != "verification"}) if isinstance(result, dict) else {}
        doc.update({"status": status, "complete": True, "closed_at": _now(),
                    "result": {"status": (result or {}).get("status") if isinstance(result, dict) else None,
                               "error": _mask_text(error)[:300] or None, "summary": summary},
                    "verification": verification})
        _atomic_write(_path(report_id), doc)
        remote = _remote_best_effort(doc)
        return {"report_id": report_id, "complete": True, "status": status,
                "path": _path(report_id), "remote_journal": remote, "s3_mirror": mirror_s3(doc)}
    except Exception as exc:
        return {"report_id": report_id, "complete": False, "status": "authorized",
                "reason": f"{type(exc).__name__}"}


def _remote_best_effort(doc: dict) -> str:
    """CloudWatch 저널(선택). 실패해도 로컬 리포트 확정에는 영향 없음."""
    try:
        from tools import execution_journal as ej
        stage = {"executed": "completed", "failed": "failed", "skipped": "skipped",
                 "blocked": "blocked"}.get(doc["status"])
        if not stage or not ej.journal_enabled():
            return "disabled"
        r = ej.record(stage, target=doc["target"], engine=doc["engine"], action=doc["action"],
                      params_hash=doc["params_hash"], decision=doc["policy"]["decision"],
                      summary=f"report:{doc['report_id']}")
        return "recorded" if r.get("recorded") else "not_recorded"
    except Exception:
        return "unavailable"


def mark_blocked(report_id: str, reason: str) -> None:
    """리포트를 열었지만 잠금/승인 단계에서 실행이 불발된 경우."""
    complete_report(report_id, {"status": "blocked", "reason": reason})


def list_incomplete() -> list[dict]:
    out = []
    try:
        for name in sorted(os.listdir(report_dir())):
            if name.endswith(".json"):
                doc = read_report(name[:-5])
                if doc and not doc.get("complete"):
                    out.append({k: doc.get(k) for k in ("report_id", "engine", "action", "target", "opened_at")})
    except OSError:
        pass
    return out


def post_action_report(fn):
    """조치 도구 데코레이터(@tool 바로 아래). 게이트가 열어 둔 리포트를 실행기 결과로 확정한다.

    functools.wraps 로 시그니처·docstring 을 유지한다(도구 스키마 불변).
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            from security import action_guard as _ag
            _ag.reset_last_gate()
        except Exception:
            _ag = None
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            gate = _ag.last_gate() if _ag else None
            if gate and gate.get("report_id"):
                complete_report(gate["report_id"], None, error=type(exc).__name__)
            raise
        gate = _ag.last_gate() if _ag else None
        if gate and gate.get("report_id") and isinstance(result, dict):
            info = complete_report(gate["report_id"], result)
            result = {**result, "post_report": {k: v for k, v in info.items() if k != "path"} |
                      {"report_id": gate["report_id"]}}
            if not info.get("complete"):
                result["report_incomplete"] = True
        return result
    return wrapper


# ─────────────────────────────────────────────────────────────────────────────
# 순수 읽기 계약 (콘솔/CLI 용) — 쓰기·삭제 없음
# ─────────────────────────────────────────────────────────────────────────────
MAX_REPORT_BYTES = 256 * 1024
_ID_RE = re.compile(r"[0-9a-f]{32}")


class ReportDirUnavailable(ReportSinkError):
    """리포트 디렉터리 없음/디렉터리 아님/접근 불가 (호출측은 503 으로 매핑)."""


def _safe_dir(directory: str | None) -> str:
    d = os.path.abspath(directory or report_dir())
    if not os.path.isdir(d) or os.path.islink(d):
        raise ReportDirUnavailable("리포트 디렉터리가 없거나 올바르지 않습니다")
    return d


def read_report_checked(report_id: str, directory: str | None = None) -> dict | None:
    """경계 검증된 단건 읽기. 없음/손상/비정상(심볼릭 링크·과대·스키마·id 불일치)은 None."""
    if not _ID_RE.fullmatch(str(report_id or "")):
        return None
    d = _safe_dir(directory)
    path = os.path.join(d, f"{report_id}.json")
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            return None
        if os.path.getsize(path) > MAX_REPORT_BYTES:
            return None
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("report_id") != report_id:
        return None
    return doc


_LIST_KEYS = ("report_id", "status", "complete", "engine", "action", "target", "opened_at", "closed_at")


def list_reports(limit: int = 50, directory: str | None = None) -> list[dict]:
    """최근 리포트 요약(최신 opened_at 순, 최대 limit<=200). 본문(params/result)은 포함하지 않는다."""
    d = _safe_dir(directory)
    limit = max(1, min(int(limit or 50), 200))
    try:
        names = [n for n in os.listdir(d) if n.endswith(".json") and _ID_RE.fullmatch(n[:-5])]
    except OSError as exc:
        raise ReportDirUnavailable(type(exc).__name__)
    names.sort(key=lambda n: os.path.getmtime(os.path.join(d, n)) if os.path.exists(os.path.join(d, n)) else 0,
               reverse=True)
    out = []
    for n in names[:limit * 2]:
        doc = read_report_checked(n[:-5], d)
        if doc:
            row = {k: doc.get(k) for k in _LIST_KEYS}
            row["decision"] = (doc.get("policy") or {}).get("decision")
            out.append(row)
        if len(out) >= limit:
            break
    out.sort(key=lambda r: str(r.get("opened_at") or ""), reverse=True)
    return out
