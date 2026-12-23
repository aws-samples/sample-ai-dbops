"""
action_guard.py — 조치 실행 경계 / 대상 DB 결속 (AUDIT S01·S02·S03·A02 대응)

모든 DB 직접 접속은 이 모듈을 거친다.

1) 대상 결속 (resolve_credential / bind_target)
   - 알람·점검 대상 DB 식별자 → credential(Secret ARN) 을 db_config.yaml 의
     targets 매핑에서만 결정한다. 매핑에 없으면 접속 거부 (fallback 없음).
   - 단일 DB 레거시 설정(credentials.readonly/action)은 targets 가 비어 있고
     ALLOW_LEGACY_SINGLE_TARGET=true 일 때만 허용한다.
   - 접속 후 실제 host 가 대상 엔드포인트 목록과 일치하는지 확인한다 (verify_connected_host).

2) 조치 게이트 (require_action_allowed) — 변경 SQL 실행 직전 서버 측 강제
   - OPERATION_MODE=report_only 이면 모든 변경 조치를 DB 연결 전에 거부
   - 정책 판정(blocked / approval / auto)
   - approval 필요 조치는 DynamoDB 승인 레코드를 실제로 조회해
     상태=APPROVED, 대상·액션·파라미터 해시 일치, TTL 이내, 미사용(1회성)을 확인 후 소비
   - 같은 대상·액션 동시 실행 방지 (DynamoDB 조건부 put, cooldown)

환경변수:
  OPERATION_MODE                  report_only(기본) | auto_execute
  AIOPS_APPROVAL_TABLE            승인 테이블 (기본 aiops-approvals)
  AIOPS_ACTION_LOCK_TABLE         조치 잠금 테이블 (미설정 시 승인 테이블 재사용)
  AIOPS_ACTION_COOLDOWN_SEC       동일 대상·액션 재실행 대기 (기본 900)
  ALLOW_LEGACY_SINGLE_TARGET      true 면 targets 미정의 시 단일 credential 허용 (기본 false)
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
import time
import threading
from datetime import datetime, timezone
from typing import Any

import yaml

_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "db_config.yaml")

# 현재 처리 중인 사건의 대상.
#   AgentCore Runtime 은 runtimeSessionId 마다 격리된 실행 환경을 사용하므로 프로세스 전역으로 보관한다
#   (Strands 도구가 별도 스레드에서 실행돼도 동일하게 보이도록 lock 보호 전역 사용).
#   설정 경로: ① 진단 시작 시 bind_investigation_target 도구 호출 ② 환경변수 AIOPS_TARGET_DB_IDENTIFIER
_lock = threading.Lock()
_bound: dict | None = None


class GuardError(PermissionError):
    """조치/접속 경계 위반. 도구는 이 예외를 잡아 BLOCKED 결과로 반환한다."""

    def __init__(self, code: str, message: str, **detail: Any):
        super().__init__(message)
        self.code = code
        self.detail = detail

    def to_result(self, action: str = "") -> dict:
        return {"status": "BLOCKED", "action": action, "guard_code": self.code,
                "reason": str(self), **{k: v for k, v in self.detail.items() if k != "secret"}}


def _load_config() -> dict:
    with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def operation_mode() -> str:
    m = os.environ.get("OPERATION_MODE", "report_only").strip().lower()
    return m if m in ("report_only", "auto_execute") else "report_only"


# ─────────────────────────────────────────────────────────────────────────────
# 1) 대상 결속
# ─────────────────────────────────────────────────────────────────────────────
# R7-AI-001: 등급 서열 — 재바인딩/도구 인자로 사람 승인 경계를 낮추지 못하게 한다.
_GRADE_RANK = {"gold": 3, "silver": 2, "bronze": 1, "none": 0}


def _grade_from_tag(db_identifier: str | None) -> str | None:
    """[FullScan3x B6-H3] db_identifier 로 신뢰된 등급을 조회한다(모델 입력이 아닌 AWS 태그).

    RDS 인스턴스/클러스터의 `monitoring:grade`(없으면 `Environment`) 태그만 신뢰한다.
    - 이름 패턴 폴백은 쓰지 않는다(식별자는 호출 맥락에서 영향받을 수 있어 완화 방향 오판 위험).
    - 조회 실패/태그 없음이면 None 을 반환해 호출부가 gold(fail-closed)로 떨어지게 한다.
    Lambda 가 아니라 원격 AgentCore Runtime 안에서 bind 될 때도 per-target 등급이 신뢰 적용된다.
    """
    if not db_identifier:
        return None
    try:
        import boto3
        rds = boto3.client("rds", region_name=os.environ.get("AWS_REGION") or None)
        arn = None
        try:
            arn = rds.describe_db_instances(DBInstanceIdentifier=db_identifier)["DBInstances"][0]["DBInstanceArn"]
        except Exception:
            try:
                arn = rds.describe_db_clusters(DBClusterIdentifier=db_identifier)["DBClusters"][0]["DBClusterArn"]
            except Exception:
                arn = None
        if not arn:
            return None
        tmap = {x["Key"]: x["Value"] for x in rds.list_tags_for_resource(ResourceName=arn).get("TagList", [])}
        g = (tmap.get("monitoring:grade") or "").lower()
        mapping = {"gold": "gold", "full": "gold", "silver": "silver",
                   "standard": "silver", "bronze": "bronze", "basic": "bronze"}
        if g in mapping:
            return mapping[g]
        env = (tmap.get("Environment") or "").lower()
        if env in ("production", "prod"):
            return "gold"
        if env in ("staging", "stg"):
            return "silver"
        if env in ("development", "dev"):
            return "bronze"
    except Exception:
        return None
    return None


def _trusted_grade(passed: str | None, db_identifier: str | None = None) -> str:
    """[AGT-004] 등급은 신뢰된 서버 컨텍스트에서만 얻는다.

    등급은 정책 완화(gold=auto→approval 격상 해제, bronze=auto 전환) 방향을 좌우하므로
    모델이 제어하는 도구 인자(passed)로 지정하게 두면 위험 조치의 위험도를 임의로 낮출 수 있다.
    따라서 모델 인자(passed)는 절대 신뢰하지 않고, 신뢰 소스만 순서대로 쓴다:
    - ① AIOPS_TARGET_GRADE 환경변수(운영자가 배포 시 명시 주입)
    - ② [FullScan3x B6-H3] db_identifier 의 AWS 태그(monitoring:grade/Environment) 신뢰 조회
         → 단일 env 로는 대상별 등급 차등이 불가능하므로, per-target 등급은 태그에서 신뢰 조회한다.
    - ③ 둘 다 없으면 가장 보수적인 등급(gold)으로 fail-closed 한다.
      (가장 보수적 = 자동실행을 가장 적게 허용하는 등급. grade_policy 에서 gold 는
       auto 를 approval 로 격상하므로 가장 안전하다.)
    """
    env_g = os.environ.get("AIOPS_TARGET_GRADE", "").strip().lower()
    if env_g in _GRADE_RANK:
        return env_g
    # [FullScan3x B6-H3] env 미설정: 모델 인자(passed) 대신 db_identifier 태그를 신뢰 조회.
    tag_g = _grade_from_tag(db_identifier)
    if tag_g in _GRADE_RANK:
        return tag_g
    # 신뢰 소스 없음: 가장 보수적 등급으로 fail-closed.
    return "gold"


def bind_target(db_identifier: str, engine: str | None = None, grade: str | None = None,
                incident_id: str | None = None) -> dict:
    """사건 대상 DB를 현재 컨텍스트에 고정한다. Runtime 은 사건 처리 시작 시 1회 호출."""
    if not db_identifier:
        raise GuardError("NO_TARGET", "대상 DB 식별자가 없습니다. fallback 하지 않습니다.")
    # [FullScan3x B6-H3] 모델이 넘긴 grade 는 불신, db_identifier 로 신뢰 조회(env > 태그 > gold).
    resolved_grade = _trusted_grade(grade, db_identifier)
    t = {"db_identifier": db_identifier, "engine": (engine or "").lower(),
         "grade": resolved_grade, "incident_id": incident_id or ""}
    global _bound
    with _lock:
        if _bound and _bound.get("db_identifier") not in (None, db_identifier) and \
                not _env_bool("AIOPS_ALLOW_REBIND", False):
            raise GuardError("TARGET_ALREADY_BOUND",
                             f"이 세션은 이미 '{_bound['db_identifier']}' 에 바인딩되어 있습니다. 다른 DB로 전환할 수 없습니다.")
        # R7-AI-001: 같은 DB 재바인딩 시 등급을 더 낮게(승인 완화 방향) 바꿀 수 없다.
        if _bound and _bound.get("db_identifier") == db_identifier:
            prev = _GRADE_RANK.get((_bound.get("grade") or "silver"), 2)
            new_r = _GRADE_RANK.get(resolved_grade, 2)
            if new_r < prev:
                raise GuardError("GRADE_DOWNGRADE_BLOCKED",
                                 f"동일 DB 재바인딩에서 등급을 낮출 수 없습니다({_bound.get('grade')} → {resolved_grade}).")
        _bound = t
    return t


def current_target() -> dict | None:
    with _lock:
        if _bound:
            return dict(_bound)
    env_t = os.environ.get("AIOPS_TARGET_DB_IDENTIFIER", "").strip()
    if env_t:
        # [PY-C8] grade 는 하드코딩 'silver' 대신 _trusted_grade 로 통일(bind_target 경로와 일치).
        # [FullScan3x B6-H3] db_identifier(env_t)를 넘겨 태그 기반 신뢰 등급 조회(env > 태그 > gold).
        return {"db_identifier": env_t, "engine": os.environ.get("AIOPS_TARGET_ENGINE", ""),
                "grade": _trusted_grade(None, env_t), "incident_id": ""}
    return None


_ENGINE_ALIASES = {
    "aurora-postgresql": "postgresql", "aurora_postgresql": "postgresql", "postgres": "postgresql",
    "rds-postgresql": "postgresql", "aurora-mysql": "mysql", "aurora_mysql": "mysql",
    "rds-mysql": "mysql", "mariadb": "mysql",
}


def _norm_engine(e: str) -> str:
    e = (e or "").lower()
    return _ENGINE_ALIASES.get(e, e)


def resolve_credential(engine: str, role: str, db_identifier: str | None = None) -> dict:
    """(engine, role, 대상) → {'secret_arn', 'endpoints', 'db_identifier'}.

    role: 'readonly' | 'action'
    db_identifier 미지정 시 현재 바인딩된 사건 대상을 사용한다.
    """
    engine = _norm_engine(engine)
    if role not in ("readonly", "action"):
        raise GuardError("BAD_ROLE", f"알 수 없는 credential 역할: {role}")
    tgt = db_identifier or (current_target() or {}).get("db_identifier")
    cfg = _load_config()
    targets = cfg.get("targets") or {}

    if targets:
        if not tgt:
            raise GuardError("NO_TARGET", "대상 DB가 바인딩되지 않았습니다. bind_target(db_identifier) 후 호출하십시오.")
        entry = targets.get(tgt)
        if entry is None:  # 클러스터 ↔ 멤버 인스턴스 별칭
            for k, v in targets.items():
                if tgt in (v.get("aliases") or []):
                    entry, tgt = v, k
                    break
        if entry is None:
            raise GuardError("UNKNOWN_TARGET", f"db_config.yaml targets 에 '{tgt}' 가 없습니다. 접속을 거부합니다.",
                             db_identifier=tgt)
        if _norm_engine(entry.get("engine", engine)) != engine:
            raise GuardError("ENGINE_MISMATCH",
                             f"대상 '{tgt}' 의 엔진은 {entry.get('engine')} 인데 {engine} 도구가 호출되었습니다.",
                             db_identifier=tgt)
        arn = (entry.get(role) or {}).get("secret_arn")
        if not arn:
            raise GuardError("NO_CREDENTIAL", f"대상 '{tgt}' 에 {role} credential 이 없습니다.", db_identifier=tgt)
        return {"secret_arn": arn, "db_identifier": tgt,
                "endpoints": [e.lower() for e in (entry.get("endpoints") or [])]}

    # 레거시 단일 대상 설정
    if not _env_bool("ALLOW_LEGACY_SINGLE_TARGET", False):
        raise GuardError("NO_TARGET_MAP",
                         "db_config.yaml 에 targets 매핑이 없습니다. 다중 DB 오접속 방지를 위해 접속을 거부합니다. "
                         "(단일 DB 환경이면 ALLOW_LEGACY_SINGLE_TARGET=true)")
    creds = cfg.get("credentials") or {}
    node = (creds.get("mysql") or {}).get(role) if engine == "mysql" else creds.get(role)
    if not node or not node.get("secret_arn"):
        raise GuardError("NO_CREDENTIAL", f"{engine} {role} credential 이 설정되지 않았습니다.")
    return {"secret_arn": node["secret_arn"], "db_identifier": tgt or "legacy-single-target", "endpoints": []}


def verify_connected_host(cred: dict, host: str) -> None:
    """Secret 의 host 가 대상 엔드포인트 목록과 일치하는지 확인 (목록이 있을 때)."""
    eps = cred.get("endpoints") or []
    if eps and (host or "").lower() not in eps:
        raise GuardError("HOST_MISMATCH",
                         f"Secret host '{host}' 가 대상 '{cred.get('db_identifier')}' 의 엔드포인트와 다릅니다.",
                         db_identifier=cred.get("db_identifier"))


# ─────────────────────────────────────────────────────────────────────────────
# 2) 조치 게이트
# ─────────────────────────────────────────────────────────────────────────────
def params_hash(action: str, db_identifier: str, params: dict | None) -> str:
    raw = json.dumps({"a": action.upper(), "t": db_identifier, "p": params or {}},
                     sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _policy_decision(engine: str, action: str, target: str, params: dict | None, grade: str | None) -> str:
    """정책 판정 → 'AUTO' | 'APPROVAL_REQUIRED' | 'BLOCKED'. 판정 불가 시 APPROVAL_REQUIRED."""
    _MAP = {"auto": "AUTO", "approval": "APPROVAL_REQUIRED", "approval_required": "APPROVAL_REQUIRED",
            "blocked": "BLOCKED"}
    try:
        from policy.policy_engine import PolicyEngine  # PRODUCTION (class)
        d = PolicyEngine().evaluate(engine=engine, action=action, target=target, params=params, grade=grade)
        return _MAP.get(str(getattr(d, "value", d)).lower(), "APPROVAL_REQUIRED")
    except ImportError:
        pass
    except Exception:
        return "APPROVAL_REQUIRED"
    try:
        from policy.policy_engine import should_auto_execute  # WORKSHOP (function)
        r = should_auto_execute(action, {**(params or {}), "grade": grade})
        return _MAP.get(str(r.get("decision", "APPROVAL_REQUIRED")).lower(), "APPROVAL_REQUIRED")
    except Exception:
        return "APPROVAL_REQUIRED"


def _ddb():
    import boto3
    return boto3.client("dynamodb", region_name=os.environ.get("AWS_REGION", "ap-northeast-2"))


def _consume_approval(approval_id: str, action: str, db_identifier: str, phash: str) -> None:
    """승인 레코드 실제 조회 + 대상/액션/파라미터/TTL 확인 + 1회성 소비(조건부 갱신)."""
    if not approval_id:
        raise GuardError("APPROVAL_REQUIRED", f"{action} 은 승인이 필요합니다. request_approval 후 승인 ID를 전달하십시오.",
                         db_identifier=db_identifier, params_hash=phash)
    table = os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approvals")  # R7-LOCK-003: 잠금 테이블과 기본값 통일
    ddb = _ddb()
    item = ddb.get_item(TableName=table, Key={"request_id": {"S": approval_id}}, ConsistentRead=True).get("Item")
    if not item:
        raise GuardError("APPROVAL_NOT_FOUND", f"승인 레코드 {approval_id} 가 없습니다.", db_identifier=db_identifier)

    def s(k):
        v = item.get(k) or {}
        return v.get("S") or v.get("N") or ""

    raw_status = s("status")
    status = raw_status.upper()
    if status != "APPROVED":
        raise GuardError("APPROVAL_NOT_APPROVED", f"승인 상태가 {status or 'UNKNOWN'} 입니다.", db_identifier=db_identifier)
    rec_target = s("instance") or s("target")
    if rec_target and rec_target != db_identifier:
        raise GuardError("APPROVAL_TARGET_MISMATCH",
                         f"승인 대상({rec_target})과 실행 대상({db_identifier})이 다릅니다.", db_identifier=db_identifier)
    rec_action = (s("action_name") or s("action")).upper()
    if rec_action and rec_action != action.upper():
        raise GuardError("APPROVAL_ACTION_MISMATCH", f"승인 액션({rec_action})과 실행 액션({action})이 다릅니다.",
                         db_identifier=db_identifier)
    rec_hash = s("params_hash")
    if not rec_hash:
        raise GuardError("APPROVAL_UNBOUND",
                         "승인 레코드에 params_hash 가 없습니다 (대상·SQL 결속 없는 승인은 사용할 수 없음).",
                         db_identifier=db_identifier)
    if rec_hash != phash:
        raise GuardError("APPROVAL_PARAMS_MISMATCH", "승인된 파라미터/SQL 과 실행 요청이 다릅니다.",
                         db_identifier=db_identifier)
    try:
        req_at = datetime.fromisoformat(s("requested_at").replace("Z", "+00:00"))
        ttl = int(s("ttl_seconds") or 600)
        if (datetime.now(timezone.utc) - req_at).total_seconds() > ttl:
            raise GuardError("APPROVAL_EXPIRED", "승인 유효시간이 지났습니다.", db_identifier=db_identifier)
    except GuardError:
        raise
    except Exception:
        raise GuardError("APPROVAL_BAD_RECORD", "승인 레코드 시각/TTL 을 해석할 수 없습니다.", db_identifier=db_identifier)
    # 1회성 소비: APPROVED → CONSUMED (동시 재사용 차단)
    try:
        ddb.update_item(
            TableName=table, Key={"request_id": {"S": approval_id}},
            UpdateExpression="SET #st = :c, consumed_at = :t",
            ConditionExpression="#st = :a",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":c": {"S": "consumed" if raw_status.islower() else "CONSUMED"},
                                       ":a": {"S": raw_status},
                                       ":t": {"S": datetime.now(timezone.utc).isoformat()}})
    except Exception:
        raise GuardError("APPROVAL_ALREADY_USED", "승인이 이미 사용되었거나 상태가 변경되었습니다.",
                         db_identifier=db_identifier)


def _acquire_action_lock(action: str, db_identifier: str, phash: str) -> str:
    """동일 대상·액션 동시 실행/재실행 방지 (cooldown 내 중복 거부).
    R7-LOCK-002: 취득 시 소유 토큰(owner_token)을 저장·반환하여, 해제는 동일 토큰일 때만 수행한다."""
    table = os.environ.get("AIOPS_ACTION_LOCK_TABLE") or os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approvals")  # R6: 해제와 동일 기본값
    cooldown = int(os.environ.get("AIOPS_ACTION_COOLDOWN_SEC", "900") or 900)
    now = int(time.time())
    key = f"lock#{db_identifier}#{action.upper()}"
    owner = uuid.uuid4().hex  # R7-LOCK-002: 이 취득의 소유 토큰
    try:
        _ddb().put_item(
            TableName=table,
            Item={"request_id": {"S": key}, "status": {"S": "LOCKED"}, "params_hash": {"S": phash},
                  "owner_token": {"S": owner},
                  "locked_at": {"N": str(now)}, "ttl_expire": {"N": str(now + cooldown)}},
            ConditionExpression="attribute_not_exists(request_id) OR ttl_expire < :now",
            ExpressionAttributeValues={":now": {"N": str(now)}})
        return owner
    except Exception as e:
        if "ConditionalCheckFailed" in str(e):
            raise GuardError("ACTION_IN_COOLDOWN",
                             f"{db_identifier} 에 {action} 이 최근 {cooldown}s 내 실행/진행 중입니다. 중복 실행을 거부합니다.",
                             db_identifier=db_identifier)
        raise GuardError("ACTION_LOCK_UNAVAILABLE", f"조치 잠금 확인 실패로 실행을 거부합니다: {e}",
                         db_identifier=db_identifier)


_NO_OWNER = ""   # 소유 토큰을 모를 때의 기본값 (빈 문자열 = 조건 없이 삭제)


def _release_action_lock(action: str, db_identifier: str, owner_token: str = _NO_OWNER) -> None:
    try:
        # R6: 취득과 동일한 기본 테이블명. R7-LOCK-002: 소유 토큰이 일치할 때만 삭제(늦게 실패한 이전 요청이 새 소유자 잠금을 삭제하지 못하게).
        table = os.environ.get("AIOPS_ACTION_LOCK_TABLE") or os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approvals")
        kwargs = {"TableName": table, "Key": {"request_id": {"S": f"lock#{db_identifier}#{action.upper()}"}}}
        if owner_token:
            kwargs["ConditionExpression"] = "owner_token = :tok"
            kwargs["ExpressionAttributeValues"] = {":tok": {"S": owner_token}}
        _ddb().delete_item(**kwargs)
    except Exception:
        pass


def require_approval(engine: str, action: str, params: dict | None = None,
                     approval_id: str = "", db_identifier: str | None = None) -> dict:
    """읽기성이지만 실제 실행되는 진단(EXPLAIN ANALYZE 등) — 모드와 무관하게 실제 승인 레코드 소비 필수."""
    tgt = db_identifier or (current_target() or {}).get("db_identifier")
    if not tgt:
        raise GuardError("NO_TARGET", "대상 DB가 바인딩되지 않았습니다.")
    phash = params_hash(action, tgt, params)
    _consume_approval(approval_id, action, tgt, phash)
    return {"db_identifier": tgt, "params_hash": phash, "approval_id": approval_id}


_CR_TRUE_TOKENS = ("1", "true", "yes", "on")
_CR_FALSE_TOKENS = ("0", "false", "no", "off")


def _cross_review_enabled_token(value) -> bool | None:
    """교차검토 활성 플래그 해석. 해석할 수 없으면 None(=설정 불명)."""
    if isinstance(value, bool):
        return value
    token = str(value if value is not None else "").strip().lower()
    if token in _CR_TRUE_TOKENS:
        return True
    if token in _CR_FALSE_TOKENS:
        return False
    return None


def _cross_review_grade_list(value) -> list | None:
    """등급 목록 해석. 비어 있거나 소문자 영문 토큰이 아니면 None(=설정 불명)."""
    if isinstance(value, str):
        items = [x.strip() for x in value.split(",") if x.strip()]
    elif isinstance(value, (list, tuple)):
        items = [str(x).strip() for x in value if str(x).strip()]
    else:
        return None
    if not items or not all(x.isalpha() and x.islower() for x in items):
        return None
    return items


def _cross_review_forces_human(grade: str | None) -> bool:
    """R3: 교차검토가 이 등급에 적용되면 자동 실행 대신 사람 승인을 강제한다.
    (교차검토는 Runtime 응답 이후 수행되므로, 실행 전 차단은 정책 단계에서 걸어야 한다)

    설정이 '불명'이면 자동 실행을 허용하지 않는다(fail-closed). Lambda 측
    aiops_common.load_model_config 는 같은 값에 대해 ValueError 로 기동을 실패시키므로,
    여기서 오탈자를 조용히 false 로 읽으면 두 경계의 판단이 어긋난다.
    """
    # [AI-05] grade=none(명시) 또는 미지정은 "등급 미지정"이므로 교차검토 강제 판단에서
    #   가장 보수적인 등급으로 취급한다. none 을 그대로 두면 grades 목록(기본 gold,silver,bronze)에
    #   들어있지 않아 g in grades 가 False 가 되어 교차검토 강제를 우회한다.
    g = (grade or "silver")
    if g == "none":
        g = "gold"
    # 1) env (Lambda 와 동일 키)
    env_enabled_raw = os.environ.get("CROSS_REVIEW_ENABLED")
    if env_enabled_raw is not None and env_enabled_raw.strip() != "":
        enabled = _cross_review_enabled_token(env_enabled_raw)
        if enabled is None:
            return True      # 값 불명 — 교차검토 여부를 알 수 없으므로 승인 강제
        if not enabled:
            return False     # 명시적으로 꺼짐
        grades = _cross_review_grade_list(os.environ.get("CROSS_REVIEW_GRADES", "gold,silver,bronze"))
        if grades is None:
            return True      # 등급 설정 불명 — 승인 강제
        return g in grades
    # 2) yaml 보강 (env 미지정 시에만). 파일이 '없으면' 미구성 → False.
    #    파일이 '있는데' 파싱/읽기 실패면 보수적으로 True(교차검토 강제=자동실행 금지).
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "model_config.yaml")
    if not os.path.exists(p):
        return False
    try:
        import yaml
        with open(p, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        node = cfg.get("cross_review") if isinstance(cfg.get("cross_review"), dict) else cfg
        raw_enabled = node.get("enabled", node.get("cross_review_enabled", cfg.get("cross_review_enabled", False)))
        enabled = _cross_review_enabled_token(raw_enabled)
        if enabled is None:
            return True      # yaml 값 불명 — 승인 강제
        if not enabled:
            return False
        grades = _cross_review_grade_list(node.get("apply_to_grades") or node.get("grades")
                                          or cfg.get("grades"))
        if grades is None:
            return True
        return g in grades
    except Exception:
        # 설정 파일은 존재하는데 읽기/파싱 실패 — 상태 불명이므로 보수적으로 승인 강제(fail-closed).
        return True


def require_action_allowed(engine: str, action: str, params: dict | None = None,
                           approval_id: str = "", db_identifier: str | None = None) -> dict:
    """변경 SQL 실행 직전에 호출. 통과하지 못하면 GuardError (DB 연결 전에 거부).

    Returns: {'db_identifier','decision','params_hash','approval_id'}
    """
    tgt = db_identifier or (current_target() or {}).get("db_identifier")
    if not tgt:
        raise GuardError("NO_TARGET", "대상 DB가 바인딩되지 않았습니다.")
    bound = current_target()
    if bound and bound.get("db_identifier") and db_identifier and db_identifier != bound["db_identifier"]:
        raise GuardError("TARGET_MISMATCH",
                         f"사건 대상({bound['db_identifier']})과 조치 대상({db_identifier})이 다릅니다.",
                         db_identifier=db_identifier)
    if operation_mode() != "auto_execute":
        raise GuardError("REPORT_ONLY",
                         "운영 모드가 report_only 입니다. DB 변경 조치는 실행하지 않고 권고만 리포트합니다.",
                         db_identifier=tgt)
    # [B8 재검토 지적2] bind_target 이 선행되지 않아 bound 가 없거나 grade 가 비면 grade=None 이 되는데,
    #   정책 엔진은 None 을 default_grade(silver)로 해석해 gold 였다면 승인이었을 조치를 auto 로 분류할 수 있다.
    #   따라서 bound.grade 가 없으면 silver 로 떨어뜨리지 말고 _trusted_grade(env→태그→gold)로 신뢰 조회해
    #   bind 누락 시에도 gold(가장 보수적)로 fail-closed 한다.
    grade = (bound or {}).get("grade") or _trusted_grade(None, tgt)
    phash = params_hash(action, tgt, params)
    decision = _policy_decision(engine, action, (params or {}).get("target", ""), params, grade)
    if decision == "AUTO" and _cross_review_forces_human(grade):
        decision = "APPROVAL_REQUIRED"   # R3: 교차검토 대상 등급은 자동 실행 금지
    if decision == "BLOCKED":
        raise GuardError("POLICY_BLOCKED", f"정책상 차단된 조치입니다: {action}", db_identifier=tgt)
    # R4: 잠금을 먼저 잡고 승인을 소비 — 잠금 실패로 SQL 미실행인데 승인만 소진되는 경로 제거
    _lock_token = _acquire_action_lock(action, tgt, phash)  # R7-LOCK-002: 소유 토큰 보관
    if decision != "AUTO":
        try:
            _consume_approval(approval_id, action, tgt, phash)
        except GuardError:
            _release_action_lock(action, tgt, _lock_token)
            raise
        except Exception as e:   # R5: 서비스 예외도 잠금 해제 후 거부
            _release_action_lock(action, tgt, _lock_token)
            raise GuardError("APPROVAL_CHECK_FAILED", f"승인 확인 중 오류로 실행을 거부합니다: {e}", db_identifier=tgt)
    return {"db_identifier": tgt, "decision": decision, "params_hash": phash, "approval_id": approval_id, "lock_token": _lock_token}
