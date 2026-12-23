"""
ai_bridge.py — 중앙 콘솔 ↔ AI 에이전트 경계 (읽기 전용 + 승인 상태 전이만)

이 모듈이 지키는 규칙:
  1) 조치를 '실행'하지 않는다. 웹에서 DB/AWS 조치가 실행되는 경로는 없다.
     승인 레코드의 상태만 바꾸고, 실제 소비·실행은 기존 런타임(AgentCore/action_guard)이 한다.
  2) 클라이언트는 전부 '주입'된다. 주입이 없으면 성공이 아니라 unavailable 을 돌려준다
     (0건을 정상으로 위장하지 않는다). enable_live 가 아니면 클라이언트를 만들지도 않는다.
  3) 실행 상태는 실제 기록(실행 저널 이벤트 / 승인 레코드 / 정책 결정 로그)에서만 만든다.
     '실행 중'·'완료'를 승인 소비만으로 추론하지 않는다.
  4) 정책 변경은 제한 방향만 허용한다(security/console_policy.py). human-only·차단·승인 필수는
     콘솔에서 완화할 수 없다.
  5) import 시 부작용 없음. AI 모듈은 레포 경로에서 지연 로드한다(sys.path 수정 없음).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

#: 승인 → 조치로 전이될 수 있는 상태(사람이 승인/거부할 수 있는 상태).
APPROVABLE_STATUSES = ("pending", "notify_failed")

#: 콘솔이 승인 UI 에서 쓰는 역할(서버가 최종 강제, UI 는 숨김만).
APPROVER_ROLES = ("approver", "admin")

#: 승인 레코드 상태 → (콘솔 표시 상태, 명시 단계). approved 를 '승인 대기'로 표시하지 않는다.
_APPROVAL_STAGE = {
    "pending": ("awaiting_approval", "awaiting_approval"),
    "notify_failed": ("awaiting_approval", "awaiting_approval_notification_failed"),
    "approved": ("unknown", "approved_waiting_execution"),
    "consumed": ("unknown", "approval_consumed_gate_passed"),
    "denied": ("unknown", "denied"),
    "expired": ("unknown", "expired"),
    "cancelled": ("unknown", "cancelled"),
}

#: 승인 테이블 기본값은 두지 않는다. 레포마다 이름이 달라서(PRODUCTION aiops-approvals,
#: WORKSHOP aiops-approval-requests) 기본값을 쓰면 '빈 목록 = 승인 없음'으로 오독된다.
APPROVAL_TABLE_ENV = "AIOPS_APPROVAL_TABLE"
_POLICY_DECISION_LOG_GROUP = "/aiops/policy-decisions"
_ID_SAFE = re.compile(r"^[A-Za-z0-9_.:#@\-]{1,200}$")

#: DynamoDB 절대 만료(epoch) 후보 속성 — 있으면 CAS 조건에 현재 시각 비교를 추가한다.
_ABSOLUTE_TTL_ATTRS = ("ttl", "expires_at_epoch", "expires_epoch", "expire_at")

#: AWS 클라이언트 경계 — 콘솔 요청이 네트워크에서 멈추지 않게 짧게 자르고 재시도하지 않는다.
CLIENT_CONNECT_TIMEOUT = 3
CLIENT_READ_TIMEOUT = 5
CLIENT_MAX_ATTEMPTS = 1


def resolve_approval_table(approval_table: Any = None, env: dict | None = None) -> str:
    """승인 테이블 이름을 인자 → 환경변수 순으로 확정한다. 추측 기본값은 없다."""
    name = str(approval_table or "").strip()
    if name:
        return name
    env = os.environ if env is None else env
    return str(env.get(APPROVAL_TABLE_ENV) or "").strip()


# ─────────────────────────────────────────────────────────────────────────────
# AI 모듈 지연 로드 (sys.path 수정·패키지 가정 없음)
# ─────────────────────────────────────────────────────────────────────────────
def _load_module(path: Path, name: str):
    if not path.is_file():
        raise ValueError(f"AI 모듈을 찾을 수 없습니다: {path.name}")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def console_policy_module(repo: Path | str):
    """ai-agent/security/console_policy.py 를 파일 경로로 로드한다."""
    return _load_module(Path(repo) / "ai-agent" / "security" / "console_policy.py",
                        "_console_policy_bridge")


def execution_journal_module(repo: Path | str):
    """ai-agent/tools/execution_journal.py 를 파일 경로로 로드한다."""
    return _load_module(Path(repo) / "ai-agent" / "tools" / "execution_journal.py",
                        "_execution_journal_bridge")


def human_only_module(repo: Path | str):
    return _load_module(Path(repo) / "ai-agent" / "security" / "human_only_guard.py",
                        "_human_only_bridge")


# ─────────────────────────────────────────────────────────────────────────────
# 정책 섹션 (sections.policies 계약 형태)
# ─────────────────────────────────────────────────────────────────────────────
def policy_catalog(repo: Path | str, overlay_path: Path | str | None = None,
                   env: dict | None = None) -> dict:
    return console_policy_module(repo).catalog(repo, overlay_path=overlay_path, env=env)


_MODE_LABELS = {
    "report_only": "수동 — 상세 리포트 후 사람이 직접 조치(기본)",
    "approval": "내부 승인 필수 — 승인 레코드 1회 소비 후에만 실행",
    "auto": "자동 조치 — 정책·등급·교차검토가 허용하는 경우에만(실행 전 로컬 리포트 기록 실패 시 실행 거부, 실행 후 상세 리포트 확정)",
}


def _mode_contract(item: dict) -> dict:
    """UI 계약 확장 필드. 실제 게이트(action_guard)가 소비하는 의미만 표시한다.

    - 'approval' 은 별도 내부 승인 필수이며 자동이 아니다.
    - 사후 리포트: 실행기 코드 경로(@post_action_report)는 연결됨(code_connected). 운영 환경 실측은 미검증(connected=false, runtime_verified=false).
    - 사람 직접 실행(HUMAN_EXECUTION_ONLY)·차단·미구현은 allowed_modes 가 비어 있다.
    """
    allowed = list(item.get("allowed_modes") or [])
    return {
        "mode_labels": {m: _MODE_LABELS[m] for m in allowed},
        "requires_internal_approval": bool(item.get("mandatory_approval") or item.get("base_mode") == "approval"
                                           or item.get("mode") == "approval"),
        "base_mode": item.get("base_mode"),
        "mandatory_approval": bool(item.get("mandatory_approval")),
        "configured_mode": item.get("overlay_mode"),
        "effective_mode": item.get("mode"),
        "approval_modes": [m for m in allowed if m == "approval"],
        "auto_post_report": {
            "supported": True, "code_connected": True,
            "connected": False, "runtime_verified": False,
            "reason": "코드 경로 연결됨(운영 환경 실측 미검증). 실행기(@post_action_report)가 로컬 durable 리포트를 실행 전 기록·실행 후 확정. 기록 불가 시 auto 실행 거부(POST_REPORT_UNAVAILABLE). 원격 AgentCore/trigger Pod 미전파, SNS/이메일 미연결.",
            "report_dir_env": "AIOPS_ACTION_REPORT_DIR",
            "read_helpers": "security.action_report.list_reports / read_report_checked (순수 읽기)",
            "report_dir_default": "ai-agent/data/action-reports",
            "schema": "aiops.action_report/v1"},
        "runtime_enforced_by": "ai-agent/security/action_guard.py (AIOPS_CONSOLE_POLICY_FILE, 제한 전용)",
        "default_mode": item.get("default_mode") or "report_only",
        "managed": bool(item.get("managed")),
    }


def policy_sections(repo: Path | str, overlay_path: Path | str | None = None,
                    env: dict | None = None) -> list[dict]:
    """GET /api/state 의 sections.policies 항목. allowed_modes 는 실제 구현된 조치만 반영한다."""
    cat = policy_catalog(repo, overlay_path=overlay_path, env=env)
    return [{
        "engine": item["engine"],
        "action": item["action"],
        "label": item["label"],
        "mode": item["mode"],
        "allowed_modes": item["allowed_modes"],
        "implemented": item["implemented"],
        "locked_reason": item["locked_reason"],
        **_mode_contract(item),
    } for item in cat["items"]]


def policy_overview(repo: Path | str, overlay_path: Path | str | None = None,
                    env: dict | None = None) -> dict:
    """정책 섹션 + 오버레이/적용 상태 메타(배너 문구 근거)."""
    cat = policy_catalog(repo, overlay_path=overlay_path, env=env)
    cp = console_policy_module(repo)
    return {
        "sections": policy_sections(repo, overlay_path=overlay_path, env=env),
        "overlay": cat["overlay"],
        "policy_file": cat["policy_file"],
        "schema": cat["schema"],
        "notes": cat["notes"],
        "runtime": {
            "env_var": cp.CONSOLE_POLICY_ENV,
            "overlay_relpath": cp.DEFAULT_OVERLAY_RELPATH,
            "deployment_required": True,
            "status": ("applied" if cat["overlay"].get("applied_to_runtime") else "config_only"),
        },
    }


def validate_policy_change(repo: Path | str, payload: Any,
                           overlay_path: Path | str | None = None,
                           env: dict | None = None) -> dict:
    return console_policy_module(repo).validate_change(repo, payload,
                                                       overlay_path=overlay_path, env=env)


def plan_policy_change(repo: Path | str, payload: Any,
                       overlay_path: Path | str | None = None,
                       env: dict | None = None) -> dict:
    """정책 변경 계획. 서버가 그대로 저장할 수 있는 file_plans 를 보장한다.

    file_plans: [{"path","relpath","format","before_text","after_text","exists","no_op",
                  "encoding","newline"}] — 같은 입력이면 같은 after_text(결정적).
    이 함수는 파일을 쓰지 않는다. 저장과 재배포는 서버·사람이 한다.
    """
    plan = console_policy_module(repo).plan_change(repo, payload,
                                                   overlay_path=overlay_path, env=env)
    plans = plan.get("file_plans")
    if not isinstance(plans, list) or not plans:
        raise ValueError("정책 변경 계획에 저장할 파일 계획(file_plans)이 없습니다.")
    for entry in plans:
        missing = [k for k in ("path", "before_text", "after_text")
                   if not isinstance(entry, dict) or k not in entry]
        if missing:
            raise ValueError(f"file_plans 항목에 필수 키가 없습니다: {', '.join(missing)}")
    return plan


def runtime_requirements(repo: Path | str) -> dict:
    """정책/저널이 실제로 적용되기 위한 배포 요구사항(사람이 수행). 코드가 켜지 않는다."""
    cp = console_policy_module(repo)
    ej = execution_journal_module(repo)
    return {
        "policy_overlay": {
            "file": cp.DEFAULT_OVERLAY_RELPATH,
            "env_var": cp.CONSOLE_POLICY_ENV,
            "effect_without_env": "기존 정책 그대로(변화 없음)",
            "effect_with_invalid_file": "런타임이 조치를 거부(fail-closed)",
            "restriction_only": True,
        },
        "execution_journal": {
            "enabled_env": ej.ENABLED_ENV,
            "log_group_env": ej.LOG_GROUP_ENV,
            "default_log_group": ej.DEFAULT_LOG_GROUP,
            "default_state": "disabled (기록·클라이언트 생성 없음)",
            "iam_required": ["logs:CreateLogStream", "logs:PutLogEvents",
                             "logs:FilterLogEvents(읽기 측)"],
        },
        "approvals": {
            "table_env": APPROVAL_TABLE_ENV,
            "default_table": None,
            "default_table_note": ("기본값 없음 — 레포별 테이블명이 다릅니다"
                                   "(PRODUCTION aiops-approvals / WORKSHOP aiops-approval-requests). "
                                   "미지정이면 승인 목록은 unavailable 입니다."),
            "iam_required": ["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Scan(목록)"],
        },
        "policy_decisions_log_group": _POLICY_DECISION_LOG_GROUP,
    }


# ─────────────────────────────────────────────────────────────────────────────
# DynamoDB 저수준 값 변환
# ─────────────────────────────────────────────────────────────────────────────
def _av_to_py(value: Any) -> Any:
    if not isinstance(value, dict) or len(value) != 1:
        return value
    (kind, raw), = value.items()
    if kind == "S":
        return raw
    if kind == "N":
        try:
            return int(raw)
        except (TypeError, ValueError):
            try:
                return float(raw)
            except (TypeError, ValueError):
                return raw
    if kind == "BOOL":
        return bool(raw)
    if kind == "NULL":
        return None
    if kind == "M":
        return {k: _av_to_py(v) for k, v in (raw or {}).items()}
    if kind in ("L", "SS", "NS"):
        return [_av_to_py(v) if kind == "L" else v for v in (raw or [])]
    return raw


def _item_to_record(item: Any) -> dict:
    if not isinstance(item, dict):
        return {}
    return {k: _av_to_py(v) for k, v in item.items()}


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _expiry(record: dict) -> tuple[str | None, bool | None]:
    """(만료 시각 ISO, 만료 여부). 해석 불가면 (None, None) — 모른다고 말한다."""
    requested = _parse_iso(record.get("requested_at"))
    try:
        ttl = int(record.get("ttl_seconds") or 0)
    except (TypeError, ValueError):
        ttl = 0
    if requested is None or ttl <= 0:
        return (None, None)
    expires = requested.timestamp() + ttl
    expires_iso = datetime.fromtimestamp(expires, tz=timezone.utc).isoformat()
    return (expires_iso, datetime.now(timezone.utc).timestamp() > expires)


def _params(record: dict) -> Any:
    raw = record.get("action_params")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw
    return raw


# ─────────────────────────────────────────────────────────────────────────────
# 승인 목록 / 승인·거부 (상태 전이만, 실행 없음)
# ─────────────────────────────────────────────────────────────────────────────
def list_approvals(repo: Path | str, *, approvals_client: Any = None,
                   approval_table: str | None = None, limit: int = 50,
                   env: dict | None = None) -> dict:
    """승인 대기/이력 목록. 클라이언트·테이블이 없으면 unavailable(0건 성공으로 위장하지 않음).

    Scan 은 전역 최신순이 아니다. 한 페이지만 읽고 그 안에서 requested_at 역순으로
    정렬하므로, 페이지가 잘리면 truncated=True 로 '부분 목록'임을 그대로 보고한다.
    """
    table = resolve_approval_table(approval_table, env)
    if not table:
        return {"status": "unavailable", "reason": "approval_table_not_configured",
                "updated_at": None, "items": [], "table": None,
                "note": (f"승인 테이블 이름이 지정되지 않았습니다({APPROVAL_TABLE_ENV} 또는 "
                         "approval_table 인자 필요). 레포마다 테이블명이 다르므로 기본값을 쓰지 않습니다.")}
    if approvals_client is None:
        return {"status": "unavailable", "reason": "no_client_injected", "updated_at": None,
                "items": [], "table": table}
    scan_limit = max(1, min(int(limit) * 4, 500))
    try:
        resp = approvals_client.scan(TableName=table, Limit=scan_limit) or {}
    except Exception as exc:
        return {"status": "unavailable", "reason": "read_failed",
                "error": type(exc).__name__, "updated_at": None,
                "items": [], "table": table}
    items: list[dict] = []
    locks = 0
    hog = human_only_module(repo)
    for raw in resp.get("Items") or []:
        record = _item_to_record(raw)
        request_id = str(record.get("request_id") or "")
        if not request_id or request_id.startswith("lock#"):
            locks += 1 if request_id.startswith("lock#") else 0
            continue
        status = str(record.get("status") or "").strip().lower()
        expires_iso, expired = _expiry(record)
        action_name = str(record.get("action_name") or record.get("action") or "")
        violation = hog.check_violation(record.get("engine", ""), action_name, _params(record))
        approvable = (status in APPROVABLE_STATUSES and bool(record.get("params_hash"))
                      and expired is False and violation is None)
        blockers: list[str] = []
        if status not in APPROVABLE_STATUSES:
            blockers.append(f"status:{status or 'unknown'}")
        if not record.get("params_hash"):
            blockers.append("params_hash_missing")
        if expired is True:
            blockers.append("expired")
        if expired is None:
            blockers.append("expiry_unknown")
        if violation is not None:
            blockers.append("human_execution_only")
        items.append({
            "request_id": request_id,
            "target": str(record.get("instance") or record.get("target") or ""),
            "engine": str(record.get("engine") or ""),
            "action": action_name,
            "params_hash": str(record.get("params_hash") or ""),
            "status": status or "unknown",
            "risk_level": str(record.get("risk_level") or ""),
            "reason": str(record.get("reason") or "")[:1000],
            "evidence_summary": str(record.get("evidence_summary") or "")[:2000],
            "requested_at": record.get("requested_at"),
            "responded_at": record.get("responded_at"),
            "responder": record.get("responder"),
            "expires_at": expires_iso,
            "expired": expired,
            "approvable": approvable,
            "blockers": blockers,
        })
    items.sort(key=lambda x: str(x.get("requested_at") or ""), reverse=True)
    scanned = len(resp.get("Items") or [])
    truncated = bool(resp.get("LastEvaluatedKey")) or scanned >= scan_limit
    return {"status": "ok", "updated_at": datetime.now(timezone.utc).isoformat(),
            "items": items[:max(1, int(limit))], "table": table,
            "excluded_lock_records": locks,
            "scanned": scanned, "scan_limit": scan_limit, "truncated": truncated,
            "partial_reason": ("scan_page_limit" if truncated else None),
            "ordering": "scan_page_then_requested_at_desc",
            "note": ("승인은 이 콘솔에서 상태만 바뀝니다. 조치 실행은 런타임 게이트가 승인을 "
                     "소비할 때 일어납니다. Scan 은 전역 최신순이 아니며, truncated=True 면 "
                     "더 오래된/다른 항목이 이 페이지 밖에 있습니다.")}


def _transition_approval(repo: Path | str, *, approvals_client: Any, request_id: str,
                         actor: str, actor_role: str, reason: str, target_status: str,
                         approval_table: str | None = None,
                         expected_params_hash: str | None = None,
                         expected_action: str | None = None,
                         expected_target: str | None = None,
                         env: dict | None = None) -> dict:
    table = resolve_approval_table(approval_table, env)
    if not table:
        raise ValueError(f"승인 테이블 이름이 지정되지 않았습니다({APPROVAL_TABLE_ENV} 또는 "
                         "approval_table 인자 필요). 상태를 바꾸지 않았습니다.")
    if approvals_client is None:
        raise ValueError("승인 테이블 클라이언트가 주입되지 않았습니다. 상태를 바꾸지 않았습니다.")
    for label, value in (("params_hash", expected_params_hash), ("action", expected_action),
                         ("target", expected_target)):
        if not str(value or "").strip():
            raise ValueError(f"화면이 보고 있던 {label} 값이 없습니다. 대상·SQL 결속 없이는 "
                             "승인/거부하지 않습니다(새로고침 후 다시 시도하십시오).")
    if str(actor_role or "").strip().lower() not in APPROVER_ROLES:
        raise ValueError("승인/거부 권한이 없는 역할입니다(approver/admin 필요).")
    actor_name = str(actor or "").strip()
    if not actor_name:
        raise ValueError("승인 주체(actor)가 없습니다.")
    reason_text = str(reason or "").strip()
    if len(reason_text) < 4:
        raise ValueError("승인/거부 사유를 4자 이상 입력하십시오.")
    rid = str(request_id or "").strip()
    if not rid or rid.startswith("lock#") or not _ID_SAFE.match(rid):
        raise ValueError("요청 ID 형식이 올바르지 않습니다.")

    try:
        resp = approvals_client.get_item(TableName=table, Key={"request_id": {"S": rid}},
                                         ConsistentRead=True) or {}
    except Exception as exc:
        raise ValueError(f"승인 레코드 조회에 실패했습니다: {type(exc).__name__}") from exc
    record = _item_to_record(resp.get("Item"))
    if not record:
        raise ValueError("승인 레코드를 찾을 수 없습니다.")

    status = str(record.get("status") or "").strip().lower()
    action_name = str(record.get("action_name") or record.get("action") or "")
    instance = str(record.get("instance") or record.get("target") or "")
    phash = str(record.get("params_hash") or "")

    hog = human_only_module(repo)
    if hog.check_violation(record.get("engine", ""), action_name, _params(record)):
        raise ValueError("서비스 DB 자체 변경(파라미터/재시작/페일오버)은 사람이 직접 수행하는 영역이며 "
                         "콘솔에서 승인할 수 없습니다.")
    if not phash:
        raise ValueError("승인 레코드에 params_hash 가 없습니다(대상·SQL 결속 없는 승인은 처리하지 않습니다).")
    if expected_params_hash != phash:
        raise ValueError("화면에 표시된 파라미터 해시와 레코드가 다릅니다. 새로고침 후 다시 시도하십시오.")
    if expected_action.upper() != action_name.upper():
        raise ValueError("화면에 표시된 액션과 레코드가 다릅니다. 새로고침 후 다시 시도하십시오.")
    if expected_target != instance:
        raise ValueError("화면에 표시된 대상과 레코드가 다릅니다. 새로고침 후 다시 시도하십시오.")
    if status not in APPROVABLE_STATUSES:
        raise ValueError(f"현재 상태({status or 'unknown'})에서는 승인/거부할 수 없습니다.")
    expires_iso, expired = _expiry(record)
    if expired is not False:
        raise ValueError("승인 유효시간이 지났거나 확인할 수 없습니다. 상태를 바꾸지 않았습니다."
                         if expired else "승인 유효시간이 지났습니다.")

    now_iso = datetime.now(timezone.utc).isoformat()
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    names = {"#st": "status"}
    values = {":new": {"S": target_status}, ":cur": {"S": status}, ":ph": {"S": phash},
              ":at": {"S": now_iso}, ":actor": {"S": actor_name[:120]},
              ":role": {"S": str(actor_role).strip().lower()},
              ":reason": {"S": reason_text[:1000]}, ":src": {"S": "central-console"}}
    condition = "#st = :cur AND params_hash = :ph"

    # 대상·액션 조건은 '실제로 레코드에 있는 속성'에만 건다(없는 속성에 조건을 걸면 항상 실패).
    target_attr = next((a for a in ("instance", "target") if record.get(a)), None)
    action_attr = next((a for a in ("action_name", "action") if record.get(a)), None)
    if target_attr is None or action_attr is None:
        raise ValueError("승인 레코드에 대상/액션 속성이 없어 조건부 전이를 만들 수 없습니다. "
                         "상태를 바꾸지 않았습니다.")
    names["#tgt"] = target_attr
    values[":tgt"] = {"S": str(record[target_attr])}
    condition += " AND #tgt = :tgt"
    names["#act"] = action_attr
    values[":act"] = {"S": str(record[action_attr])}
    condition += " AND #act = :act"

    # 유효시간 근거(읽은 값)를 조건에 그대로 넣는다 — 읽고 쓰는 사이에 TTL/요청시각이
    # 바뀌었으면 전이를 실패시킨다. 절대 epoch 속성이 있으면 '지금' 유효한지도 조건으로 건다.
    ttl_conditions: list[str] = []
    if record.get("requested_at") is not None:
        names["#req"] = "requested_at"
        values[":req"] = {"S": str(record["requested_at"])}
        ttl_conditions.append("#req = :req")
    if record.get("ttl_seconds") is not None:
        names["#ttls"] = "ttl_seconds"
        values[":ttls"] = {"N": str(int(record["ttl_seconds"]))}
        ttl_conditions.append("#ttls = :ttls")
    absolute_attr = next((a for a in _ABSOLUTE_TTL_ATTRS
                          if isinstance(record.get(a), (int, float))), None)
    if absolute_attr is not None:
        names["#abs"] = absolute_attr
        values[":abs"] = {"N": str(int(record[absolute_attr]))}
        values[":now"] = {"N": str(now_epoch)}
        ttl_conditions.append("#abs = :abs")
        ttl_conditions.append("#abs > :now")
    if not ttl_conditions:
        raise ValueError("승인 레코드에 유효시간 근거(requested_at/ttl)가 없어 조건부 전이를 "
                         "만들 수 없습니다. 상태를 바꾸지 않았습니다.")
    condition += " AND " + " AND ".join(ttl_conditions)

    update = ("SET #st = :new, responded_at = :at, responder = :actor, "
              "console_actor = :actor, console_actor_role = :role, "
              "console_reason = :reason, console_source = :src")
    try:
        updated = approvals_client.update_item(
            TableName=table, Key={"request_id": {"S": rid}},
            UpdateExpression=update, ConditionExpression=condition,
            ExpressionAttributeNames=names, ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW") or {}
    except Exception as exc:
        text = f"{type(exc).__name__}: {exc}"
        if "ConditionalCheckFailed" in text:
            raise ValueError("레코드가 이미 변경되었거나 유효시간이 지났습니다(동시 처리). "
                             "새로고침 후 다시 확인하십시오.") from exc
        raise ValueError(f"승인 상태 변경에 실패했습니다: {type(exc).__name__}") from exc

    # 쓰기 결과를 되읽어 상태를 확인한다. 확인 못 하면 '성공'이라고 말하지 않는다.
    written = _item_to_record(updated.get("Attributes"))
    confirmed_status = str(written.get("status") or "").strip().lower()
    if not confirmed_status:
        try:
            back = approvals_client.get_item(TableName=table, Key={"request_id": {"S": rid}},
                                             ConsistentRead=True) or {}
            confirmed_status = str(_item_to_record(back.get("Item")).get("status")
                                   or "").strip().lower()
        except Exception as exc:
            raise ValueError("상태 변경 후 확인 조회에 실패했습니다: "
                             f"{type(exc).__name__}. 목록을 새로고침해 실제 상태를 확인하십시오.") from exc
    if confirmed_status != target_status:
        raise ValueError(f"상태 변경을 확인하지 못했습니다(확인된 상태: "
                         f"{confirmed_status or 'unknown'}). 목록을 새로고침하십시오.")

    return {
        "request_id": rid, "status": confirmed_status, "previous_status": status,
        "status_confirmed": True,
        "target": instance, "engine": str(record.get("engine") or ""),
        "action": action_name, "params_hash": phash, "expires_at": expires_iso,
        "responded_at": now_iso, "executed": False,
        "note": ("상태만 변경했습니다. 조치는 런타임 게이트(action_guard)가 이 승인을 "
                 "검증·소비할 때만 실행됩니다. 콘솔이 DB/AWS 를 직접 호출하지 않습니다."),
        "audit": {"at": now_iso, "actor": actor_name[:120],
                  "actor_role": str(actor_role).strip().lower(),
                  "operation": ("approve_execution" if target_status == "approved"
                                else "deny_execution"),
                  "request_id": rid, "target": instance, "action": action_name,
                  "params_hash": phash, "reason": reason_text[:1000],
                  "source": "central-console", "previous_status": status},
    }


def approve_execution(repo: Path | str, *, approvals_client: Any = None, request_id: str,
                      actor: str, actor_role: str, reason: str,
                      approval_table: str | None = None,
                      expected_params_hash: str | None = None,
                      expected_action: str | None = None,
                      expected_target: str | None = None,
                      env: dict | None = None) -> dict:
    """승인 레코드를 pending/notify_failed → approved 로 조건부 전이한다(실행하지 않음).

    expected_params_hash/expected_action/expected_target 은 모두 필수다.
    """
    return _transition_approval(repo, approvals_client=approvals_client, request_id=request_id,
                                actor=actor, actor_role=actor_role, reason=reason,
                                target_status="approved", approval_table=approval_table,
                                expected_params_hash=expected_params_hash,
                                expected_action=expected_action,
                                expected_target=expected_target, env=env)


def deny_execution(repo: Path | str, *, approvals_client: Any = None, request_id: str,
                   actor: str, actor_role: str, reason: str,
                   approval_table: str | None = None,
                   expected_params_hash: str | None = None,
                   expected_action: str | None = None,
                   expected_target: str | None = None,
                   env: dict | None = None) -> dict:
    """승인 레코드를 pending/notify_failed → denied 로 조건부 전이한다(expected_* 모두 필수)."""
    return _transition_approval(repo, approvals_client=approvals_client, request_id=request_id,
                                actor=actor, actor_role=actor_role, reason=reason,
                                target_status="denied", approval_table=approval_table,
                                expected_params_hash=expected_params_hash,
                                expected_action=expected_action,
                                expected_target=expected_target, env=env)


# ─────────────────────────────────────────────────────────────────────────────
# 실행 현황 (실행 저널 + 승인 레코드 + 정책 결정 로그)
# ─────────────────────────────────────────────────────────────────────────────
def _approval_items(repo: Path | str, approvals: dict) -> list[dict]:
    ej = execution_journal_module(repo)
    items: list[dict] = []
    for record in approvals.get("items") or []:
        status, stage = _APPROVAL_STAGE.get(record["status"], ("unknown", record["status"]))
        exec_id = ej.execution_id(record["target"], record["action"], record["params_hash"])
        evidence = [f"approval:{record['request_id']}", f"approval_status:{record['status']}"]
        if record.get("expires_at"):
            evidence.append(f"approval_expires_at:{record['expires_at']}")
        if record.get("responder"):
            evidence.append(f"responder:{record['responder']}")
        items.append({
            "id": exec_id, "target": record["target"], "engine": record["engine"],
            "status": status, "stage": stage,
            "started_at": record.get("requested_at") or "",
            "updated_at": record.get("responded_at") or record.get("requested_at") or "",
            "summary": record.get("reason") or "",
            "evidence": [{"stage": stage, "at": record.get("requested_at") or "", "detail": d}
                         for d in evidence],
            "actions": [record["action"]] if record["action"] else [],
            "links": [], "status_source": "approval_record",
            "approval_status": record["status"], "params_hash": record["params_hash"],
        })
    return items


def _merge(journal_items: list[dict], approval_items: list[dict]) -> list[dict]:
    """같은 실행 식별자면 저널(더 늦은 경계)을 상태로 쓰고 승인 근거를 합친다."""
    merged: dict[str, dict] = {}
    for item in approval_items:
        merged[item["id"]] = dict(item)
    for item in journal_items:
        existing = merged.get(item["id"])
        if existing is None:
            merged[item["id"]] = dict(item)
            merged[item["id"]].setdefault("stage", item["status"])
            continue
        combined = dict(existing)
        combined.update({k: v for k, v in item.items() if k not in ("evidence",)})
        combined["stage"] = item.get("status")
        combined["status_source"] = "execution_journal+approval_record"
        combined["evidence"] = existing.get("evidence", []) + item.get("evidence", [])
        if existing.get("started_at") and (not combined.get("started_at")
                                           or existing["started_at"] < combined["started_at"]):
            combined["started_at"] = existing["started_at"]
        combined["approval_status"] = existing.get("approval_status")
        merged[item["id"]] = combined
    return sorted(merged.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)


def policy_decisions(repo: Path | str, *, logs_client: Any = None,
                     log_group: str | None = None, limit: int = 50,
                     window_minutes: int = 180, now_ms: int | None = None) -> dict:
    """정책 결정 감사 로그(/aiops/policy-decisions). 클라이언트 없으면 unavailable.

    시간 경계 없이 읽으면 CloudWatch 가 가장 오래된 로그부터 주므로 최근 창을 강제한다.
    """
    group = log_group or _POLICY_DECISION_LOG_GROUP
    if logs_client is None:
        return {"status": "unavailable", "reason": "no_client_injected", "items": [],
                "log_group": group, "truncated": False, "window": None}
    capped = max(1, min(int(limit), 500))
    import time as _time
    now = int(now_ms if now_ms is not None else _time.time() * 1000)
    start = now - max(1, int(window_minutes)) * 60_000
    window = {"start_ms": start, "window_minutes": max(1, int(window_minutes))}
    try:
        resp = logs_client.filter_log_events(logGroupName=group, limit=capped,
                                             startTime=start) or {}
    except Exception as exc:
        return {"status": "unavailable", "reason": "read_failed",
                "error": type(exc).__name__, "items": [], "log_group": group,
                "truncated": False, "window": window}
    items: list[dict] = []
    for event in resp.get("events") or []:
        try:
            doc = json.loads(event.get("message") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(doc, dict) or "decision" not in doc:
            continue
        items.append({"at": doc.get("timestamp"), "action": doc.get("action"),
                      "decision": doc.get("decision"), "reason": str(doc.get("reason") or "")[:500],
                      "risk_level": doc.get("risk_level")})
    items.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
    raw_count = len(resp.get("events") or [])
    truncated = bool(resp.get("nextToken")) or raw_count >= capped
    return {"status": "ok", "items": items, "log_group": group, "scanned": raw_count,
            "limit": capped, "truncated": truncated, "window": window,
            "partial_reason": ("limit_or_next_token" if truncated else None)}


def executions(repo: Path | str, *, logs_client: Any = None, approvals_client: Any = None,
               approval_table: str | None = None, journal_log_group: str | None = None,
               limit: int = 50, window_minutes: int | None = None,
               env: dict | None = None) -> dict:
    """GET /api/state 의 executions. 실제 기록만 사용하며, 기록이 없으면 unavailable."""
    ej = execution_journal_module(repo)
    group = journal_log_group or ej.DEFAULT_LOG_GROUP
    sources: list[dict] = []

    read_kwargs = {"log_group": group, "limit": max(limit * 4, 100)}
    if window_minutes is not None:
        read_kwargs["window_minutes"] = int(window_minutes)
    journal = ej.read_events(logs_client, **read_kwargs)
    journal_items = (ej.executions_from_events(journal["events"], limit=limit)
                     if journal["status"] == "ok" else [])
    sources.append({"name": "execution_journal", "status": journal["status"],
                    "detail": journal.get("error") or journal.get("reason") or
                    f"{len(journal.get('events') or [])} events", "log_group": group,
                    "truncated": bool(journal.get("truncated")),
                    "window": journal.get("window")})

    approvals = list_approvals(repo, approvals_client=approvals_client,
                               approval_table=approval_table, limit=limit, env=env)
    approval_items = _approval_items(repo, approvals) if approvals["status"] == "ok" else []
    sources.append({"name": "approval_records", "status": approvals["status"],
                    "detail": approvals.get("error") or approvals.get("reason") or
                    f"{len(approvals.get('items') or [])} records",
                    "table": approvals.get("table"),
                    "truncated": bool(approvals.get("truncated"))})

    ok = [s for s in sources if s["status"] == "ok"]
    if not ok:
        return {"status": "unavailable", "reason": "no_source_available", "updated_at": None,
                "items": [], "sources": sources,
                "note": "실행 기록 소스에 접근하지 못했습니다. 0건이 아니라 '확인 불가'입니다."}
    items = _merge(journal_items, approval_items)[:max(1, int(limit))]
    truncated = any(s.get("truncated") for s in sources)
    return {
        "status": "ok" if len(ok) == len(sources) else "degraded",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "items": items, "sources": sources, "truncated": truncated,
        "partial_reason": ("source_truncated" if truncated else None),
        "note": ("상태는 기록된 경계에서만 나옵니다. 승인 레코드만 있는 항목은 '실행 중/완료'로 "
                 "표시하지 않습니다(approved → unknown + stage=approved_waiting_execution)."),
    }


# ─────────────────────────────────────────────────────────────────────────────
# 읽기 리더 (클라이언트 주입 / enable_live 일 때만 생성)
# ─────────────────────────────────────────────────────────────────────────────
class ExecutionReader:
    """콘솔 서버가 보관하는 읽기 핸들. 라이브가 아니면 클라이언트를 만들지 않는다."""

    def __init__(self, repo: Path | str, *, logs_client: Any = None,
                 approvals_client: Any = None, approval_table: str | None = None,
                 journal_log_group: str | None = None, policy_log_group: str | None = None,
                 enable_live: bool = False, client_factory: Callable[[str], Any] | None = None,
                 region: str | None = None, env: dict | None = None):
        self.repo = Path(repo)
        self.enable_live = bool(enable_live)
        self.env = env
        self.approval_table = resolve_approval_table(approval_table, env) or None
        self.journal_log_group = journal_log_group
        self.policy_log_group = policy_log_group or _POLICY_DECISION_LOG_GROUP
        self.region = region
        self._factory = client_factory
        self._logs = logs_client
        self._approvals = approvals_client
        self.errors: list[str] = []

    def _client(self, kind: str, cached: Any) -> Any:
        if cached is not None:
            return cached
        if not self.enable_live:
            return None     # 라이브 비활성: 네트워크·클라이언트 생성 없음
        factory = self._factory
        if factory is None:
            def factory(service: str):
                import boto3
                return boto3.client(service, region_name=self.region or None,
                                    config=self._boto_config())
        try:
            return factory(kind)
        except Exception as exc:
            self.errors.append(f"{kind}:{type(exc).__name__}")
            return None

    @staticmethod
    def _boto_config():
        """연결/읽기 타임아웃과 재시도 1회 — 콘솔 요청이 AWS 지연에 매달리지 않게."""
        from botocore.config import Config
        return Config(connect_timeout=CLIENT_CONNECT_TIMEOUT,
                      read_timeout=CLIENT_READ_TIMEOUT,
                      retries={"max_attempts": CLIENT_MAX_ATTEMPTS, "mode": "standard"})

    @property
    def logs_client(self) -> Any:
        self._logs = self._client("logs", self._logs)
        return self._logs

    @property
    def approvals_client(self) -> Any:
        self._approvals = self._client("dynamodb", self._approvals)
        return self._approvals

    def status(self) -> dict:
        return {"repo": str(self.repo), "enable_live": self.enable_live,
                "logs_client": self._logs is not None,
                "approvals_client": self._approvals is not None,
                "approval_table": self.approval_table,
                "approval_table_configured": bool(self.approval_table),
                "client_timeouts": {"connect_s": CLIENT_CONNECT_TIMEOUT,
                                    "read_s": CLIENT_READ_TIMEOUT,
                                    "max_attempts": CLIENT_MAX_ATTEMPTS},
                "journal_log_group": (self.journal_log_group
                                      or execution_journal_module(self.repo).DEFAULT_LOG_GROUP),
                "policy_log_group": self.policy_log_group,
                "client_errors": list(self.errors),
                "note": ("enable_live 가 아니면 클라이언트를 만들지 않으며 모든 읽기는 "
                         "unavailable 로 보고됩니다(0건 성공 아님).")}

    def executions(self, limit: int = 50, window_minutes: int | None = None) -> dict:
        return executions(self.repo, logs_client=self.logs_client,
                          approvals_client=self.approvals_client,
                          approval_table=self.approval_table,
                          journal_log_group=self.journal_log_group, limit=limit,
                          window_minutes=window_minutes, env=self.env)

    def approvals(self, limit: int = 50) -> dict:
        return list_approvals(self.repo, approvals_client=self.approvals_client,
                              approval_table=self.approval_table, limit=limit, env=self.env)

    def policy_decisions(self, limit: int = 50) -> dict:
        return policy_decisions(self.repo, logs_client=self.logs_client,
                                log_group=self.policy_log_group, limit=limit)

    def approve(self, **kwargs: Any) -> dict:
        return approve_execution(self.repo, approvals_client=self.approvals_client,
                                 approval_table=self.approval_table, **kwargs)

    def deny(self, **kwargs: Any) -> dict:
        return deny_execution(self.repo, approvals_client=self.approvals_client,
                              approval_table=self.approval_table, **kwargs)


def create_execution_reader(repo: Path | str, *, logs_client: Any = None,
                            approvals_client: Any = None, approval_table: str | None = None,
                            journal_log_group: str | None = None,
                            policy_log_group: str | None = None, enable_live: bool = False,
                            client_factory: Callable[[str], Any] | None = None,
                            region: str | None = None,
                            env: dict | None = None) -> ExecutionReader:
    """읽기 리더를 만든다. enable_live=False(기본)면 AWS 클라이언트를 생성하지 않는다.

    approval_table 은 인자 또는 AIOPS_APPROVAL_TABLE 로만 정해진다(추측 기본값 없음).
    """
    return ExecutionReader(repo, logs_client=logs_client, approvals_client=approvals_client,
                           approval_table=approval_table, journal_log_group=journal_log_group,
                           policy_log_group=policy_log_group, enable_live=enable_live,
                           client_factory=client_factory, region=region, env=env)


__all__ = [
    "APPROVABLE_STATUSES", "APPROVER_ROLES", "APPROVAL_TABLE_ENV", "ExecutionReader",
    "resolve_approval_table",
    "console_policy_module", "execution_journal_module", "human_only_module",
    "policy_catalog", "policy_sections", "policy_overview",
    "validate_policy_change", "plan_policy_change", "runtime_requirements",
    "list_approvals", "approve_execution", "deny_execution",
    "policy_decisions", "executions", "create_execution_reader",
]
