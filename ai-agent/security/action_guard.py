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
  AIOPS_APPROVAL_TABLE            승인 테이블 (기본 aiops-approval-requests)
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

try:
    from . import target_registry
except ImportError:      # security 디렉터리만 경로에 두고 단독으로 들여올 때
    import target_registry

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


# 에이전트 읽기 계정이 모든 스키마의 테이블을 읽는 엔진 (bootstrap/src/bootstrap.py 가 주는 권한)
_AGENT_ACCOUNT_READS_ALL = frozenset({"postgresql"})


def _load_config() -> dict:
    with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    # 실행 중에 읽는 대상 목록 (AIOPS_TARGETS_S3: 콘솔이 모니터링 대상으로 만든 파일). 설정이 없으면 꾸러미의
    # db_config.yaml 만 쓴다 (예전 동작 그대로).
    # 목록을 쓰는 배포에서 진단(readonly)에 쓰는 계정은 "더 넓게 읽는 쪽" 이다 (2026-12-03 실측, AI_STACK_DEPLOYER_ko.md):
    #   - MySQL: 모니터링 계정 (SELECT ON *.*). 에이전트 읽기 계정은 계정을 만들 때 있던 스키마만 읽어, 그 뒤에 만든
    #     스키마의 테이블이 보이지 않는다 (2026-12-04 까지는 workshop_% 스키마만 읽었다).
    #   - PostgreSQL: 꾸러미에 에이전트 읽기 계정이 있으면 그것 (pg_read_all_data 가 있다). 모니터링 계정은 만든 때에 따라
    #     pg_monitor 뿐이어서 사용자 테이블의 통계 · 실행 계획을 읽지 못할 수 있다.
    #   꾸러미에만 있는 정보(조치 계정 등)는 그대로 두고, 에이전트 계정이 없는 대상은 엔진과 무관하게 모니터링 계정으로 조회한다.
    if target_registry.configured():
        listed = target_registry.db_config_targets()
        merged = dict(listed)
        for key, entry in (cfg.get("targets") or {}).items():
            merged[key] = {**listed.get(key, {}), **(entry or {})}
            if key in listed and merged[key].get("engine") not in _AGENT_ACCOUNT_READS_ALL:
                merged[key]["readonly"] = listed[key]["readonly"]
        cfg["targets"] = merged
    return cfg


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
                incident_id: str | None = None, database: str | None = None) -> dict:
    """사건 대상 DB를 현재 컨텍스트에 고정한다. Runtime 은 사건 처리 시작 시 1회 호출.

    database: PostgreSQL 대상에서 접속할 데이터베이스. PostgreSQL 서버 하나에는 데이터베이스가 여럿 있고 한 접속은
    그중 하나만 본다. 진단 도구는 호출의 database 인자를, 조치 실행기는 승인된 단계의 database 인자를 준다
    (형식은 여기서 다시 확인한다). 없으면 시크릿의 dbname 또는 기본값(postgres)으로 접속한다.
    """
    if not db_identifier:
        raise GuardError("NO_TARGET", "대상 DB 식별자가 없습니다. fallback 하지 않습니다.")
    # [FullScan3x B6-H3] 모델이 넘긴 grade 는 불신, db_identifier 로 신뢰 조회(env > 태그 > gold).
    resolved_grade = _trusted_grade(grade, db_identifier)
    t = {"db_identifier": db_identifier, "engine": (engine or "").lower(),
         "grade": resolved_grade, "incident_id": incident_id or ""}
    if database:
        if not target_registry.DATABASE_RE.fullmatch(str(database)):
            raise GuardError("BAD_DATABASE", "대상의 데이터베이스 이름 형식이 맞지 않습니다. 접속하지 않습니다.",
                             db_identifier=db_identifier)
        t["database"] = str(database)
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
    requested = tgt             # 아래에서 별칭(구성 인스턴스 → 클러스터)으로 바뀌기 전의 이름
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
        block = entry.get(role) or {}
        arn = block.get("secret_arn")
        if not arn:
            raise GuardError("NO_CREDENTIAL", f"대상 '{tgt}' 에 {role} credential 이 없습니다.", db_identifier=tgt)
        out = {"secret_arn": arn, "db_identifier": tgt,
               "endpoints": [e.lower() for e in (entry.get("endpoints") or [])]}
        if engine == "postgresql":
            # 이 호출이 접속할 데이터베이스: 결속할 때 받은 값 (없으면 시크릿의 dbname · 기본값). 다른 대상에는 쓰지 않는다
            bound = current_target() or {}
            if bound.get("database") and bound.get("db_identifier") in (tgt, requested):
                out["dbname"] = bound["database"]
        if block.get("format"):
            # 모니터링 계정 (실행 중에 읽는 대상 목록에서 온 항목): 시크릿에는 비밀번호만 있고,
            # 주소·포트·사용자 이름은 대상 목록이 준다 → open_login 이 RDS API 로 주소를 한 번 더 대조한다.
            out["login"] = {"format": block["format"], "username": block.get("username"),
                            "host": block.get("host"), "port": block.get("port"), "kind": entry.get("kind")}
        return out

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


_ENDPOINT_TTL_SEC = 300
_endpoint_cache: dict = {}


def verify_rds_endpoint(db_identifier: str | None, kind: str | None, host: str) -> None:
    """대상 목록이 준 주소가 이 계정의 그 RDS 리소스 주소인지 RDS API 로 대조한다.

    모니터링 계정의 시크릿에는 host 가 없어 verify_connected_host 만으로는 "시크릿 ↔ 주소" 결속이 없다.
    목록 파일만 믿고 접속하지 않도록, 식별자로 조회한 실제 엔드포인트와 같을 때만 접속을 허용한다.
    """
    if not db_identifier or not host:
        raise GuardError("NO_TARGET", "대상 DB 식별자 또는 주소가 없습니다. 접속하지 않습니다.")
    key, now = (db_identifier, kind), time.time()
    hit = _endpoint_cache.get(key)
    if not hit or not 0 <= now - hit[0] < _ENDPOINT_TTL_SEC:
        import boto3

        rds = boto3.client("rds", region_name=os.environ.get("AWS_REGION") or None)
        try:
            if kind == "aurora_cluster":
                row = rds.describe_db_clusters(DBClusterIdentifier=db_identifier)["DBClusters"][0]
                found = {str(row.get("Endpoint") or "").lower()}
            else:
                row = rds.describe_db_instances(DBInstanceIdentifier=db_identifier)["DBInstances"][0]
                found = {str((row.get("Endpoint") or {}).get("Address") or "").lower()}
        except Exception as error:
            raise GuardError("TARGET_LOOKUP_FAILED",
                             f"대상 '{db_identifier}' 를 RDS 에서 확인하지 못했습니다 ({type(error).__name__}). 접속하지 않습니다.",
                             db_identifier=db_identifier) from None
        hit = (now, found - {""})
        _endpoint_cache[key] = hit
    if host.lower() not in hit[1]:
        raise GuardError("HOST_MISMATCH",
                         f"대상 목록의 주소가 '{db_identifier}' 의 실제 엔드포인트와 다릅니다. 접속하지 않습니다.",
                         db_identifier=db_identifier)


def open_login(cred: dict, default_port: int, default_dbname: str | None = None) -> dict:
    """resolve_credential 의 결과 → 접속 정보 {host, port, username, password, dbname}.

    시크릿 값은 여기서만 읽고, 오류 문장에 넣지 않는다.
      - 에이전트 계정 시크릿 (JSON: host · username · password): 예전과 같다.
      - 모니터링 계정 (cred["login"]): 시크릿은 비밀번호만 든 문자열(password) 또는 {"username", "password"}(json).
        주소·포트·사용자 이름은 대상 목록이 주고, 주소는 RDS API 로 대조한 뒤에 쓴다.
    """
    import boto3

    raw = boto3.client("secretsmanager").get_secret_value(SecretId=cred["secret_arn"])["SecretString"]
    login = cred.get("login")
    if not login:
        secret = json.loads(raw)
        verify_connected_host(cred, secret.get("host", ""))
        return {"host": secret["host"], "port": secret.get("port", default_port), "username": secret["username"],
                "password": secret["password"], "dbname": cred.get("dbname") or secret.get("dbname", default_dbname)}
    host = str(login.get("host") or "").lower()
    verify_connected_host(cred, host)
    verify_rds_endpoint(cred.get("db_identifier"), login.get("kind"), host)
    username, password = login.get("username"), raw
    if login.get("format") == "json":
        try:
            secret = json.loads(raw)
        except ValueError:
            secret = None
        if not isinstance(secret, dict):
            raise GuardError("BAD_SECRET", f"대상 '{cred.get('db_identifier')}' 의 모니터링 계정 시크릿이 JSON 이 아닙니다.",
                             db_identifier=cred.get("db_identifier"))
        username, password = secret.get("username") or username, secret.get("password")
    if not isinstance(username, str) or not username or not isinstance(password, str) or not password:
        raise GuardError("BAD_SECRET", f"대상 '{cred.get('db_identifier')}' 의 모니터링 계정 시크릿에 사용자 이름 또는 비밀번호가 없습니다.",
                         db_identifier=cred.get("db_identifier"))
    return {"host": host, "port": login.get("port") or default_port, "username": username, "password": password,
            "dbname": cred.get("dbname") or default_dbname}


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
    table = os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approval-requests")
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
    """동일 대상·액션 동시 실행/재실행 방지 (cooldown 내 중복 거부)."""
    table = os.environ.get("AIOPS_ACTION_LOCK_TABLE") or os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approval-requests")
    cooldown = int(os.environ.get("AIOPS_ACTION_COOLDOWN_SEC", "900") or 900)
    now = int(time.time())
    key = f"lock#{db_identifier}#{action.upper()}"
    owner = uuid.uuid4().hex  # R7-LOCK-002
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
        # R6: 취득(_acquire_action_lock)과 동일한 기본 테이블명을 사용해야 해제가 같은 레코드를 가리킨다
        table = os.environ.get("AIOPS_ACTION_LOCK_TABLE") or os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approval-requests")
        kwargs = {"TableName": table, "Key": {"request_id": {"S": f"lock#{db_identifier}#{action.upper()}"}}}
        if owner_token:  # R7-LOCK-002: 소유 토큰 일치 시만 삭제
            kwargs["ConditionExpression"] = "owner_token = :tok"
            kwargs["ExpressionAttributeValues"] = {":tok": {"S": owner_token}}
        _ddb().delete_item(**kwargs)
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# R8-LOCK-004: 조치 SQL 직전 소유권 확인 잠금 연장
# ─────────────────────────────────────────────────────────────────────────────
# 유지보수 조치에 실제로 적용되는 statement_timeout(기본 600초, 환경변수 상한 780초)이
# 배포된 cooldown 보다 길다 — executor/template.yaml 은 AIOPS_ACTION_COOLDOWN_SEC: "300"
# 을 설정한다(이 모듈의 기본값 900 은 템플릿이 값을 주지 않는 환경에서만 쓰인다).
# 그래서 첫 조치가 아직 DB 에서 실행 중인데 ttl_expire 가 지나, 같은 대상·액션을
# 다른 호출자가 다시 취득할 수 있다. cooldown 설정을 바꾸지 않고, 조치 SQL 직전 1회
# 조건부 UpdateItem 으로 lease 만 실제 timeout + 정리 여유만큼 늘린다.
#
# 설계값(측정값 아님):
#   LOCK_LEASE_CLEANUP_MARGIN_SEC=120 — 조치 SQL 종료 후 결과 조립·커서/연결 close·반환과
#     이 연장 요청 자체의 왕복(SDK 기본 재시도 포함)을 덮기 위한 보수적 여유. 기본 600초
#     timeout 이면 lease 720초로, Lambda 상한 900초 안에 연결·사전검사용 180초를 남긴다.
#   LOCK_LEASE_MAX_SEC=900 — executor/template.yaml Timeout: 900 을 lease 상한으로 쓴다.
#     Lambda 가 죽은 뒤에도 서버 측 SQL 은 살아 있을 수 있어 "프로세스 사망 후 lease 는
#     불필요"라고 단정하지 않는다. 상한을 둔 이유는 한 번의 조건부 갱신으로 무한정 긴
#     차단을 만들지 않기 위한 보수적 절단이다. 또한 이 lease 는 invocation 시작이 아니라
#     "연장 시점"부터 계산된다 — 후보는 Lambda 남은 실행시간(context)과 결속되지 않는다.
#   LOCK_LEASE_MIN_SPARE_SEC=30 — 갱신 응답이 돌아온 직후 남은 lease 가 적용 timeout +30초
#     미만이면 조치 SQL 을 보내지 않는다(왕복 지연이 여유를 먹은 경우).
LOCK_LEASE_CLEANUP_MARGIN_SEC = 120
LOCK_LEASE_MAX_SEC = 900
LOCK_LEASE_MIN_SPARE_SEC = 30


def _action_lock_table() -> str:
    """조치 잠금 레코드 테이블 — 취득/해제와 동일한 기본값.

    기존 취득/해제 호출부는 최소 변경 원칙으로 그대로 둔다(같은 식을 쓴다).
    """
    return os.environ.get("AIOPS_ACTION_LOCK_TABLE") or os.environ.get("AIOPS_APPROVAL_TABLE", "aiops-approval-requests")


def _extend_action_lock(action: str, db_identifier: str, owner_token: str,
                        params_hash_value: str, needed_sec: int) -> dict:
    """조치 SQL 직전 1회, 소유권을 확인하며 잠금 만료(ttl_expire)를 연장한다.

    조건:
      - 키가 같은 액션·대상(lock#<db_identifier>#<ACTION>)이고,
      - owner_token 이 이번 취득의 토큰과 같고,
      - 잠금 레코드의 params_hash 가 이번 조치의 해시와 같고(액션·대상·SQL 파라미터 결속),
      - 아직 만료되지 않았고(만료된 소유자의 부활 금지),
      - 관측한 ttl_expire 에 대한 CAS 로 경쟁 갱신과 겹치지 않고,
      - 기존 만료시간이 이미 더 길면 줄이지 않는다(ttl_expire 를 건드리지 않는
        조건부 갱신으로 소유권·미만료만 원자적으로 재확인한다).

    실패·조건 불일치·응답 불명·왕복 후 남은 lease 부족은 모두 GuardError 다. 호출부는
    조치 SQL 을 보내지 않고, 잠금도 해제하지 않는다(미실행이 확정된 기존 경로만 해제).
    실패 후 자동 재시도·자동 삭제·자동 DROP 은 하지 않는다.

    Returns: {'ttl_expire','lease_remaining_sec','lease_sec','needed_sec','extended'}
    """
    if not owner_token:
        raise GuardError("LOCK_OWNER_UNKNOWN",
                         "조치 잠금 소유 토큰이 없어 소유권을 확인할 수 없습니다. 조치를 실행하지 않습니다.",
                         db_identifier=db_identifier)
    try:
        needed = int(needed_sec)
    except (TypeError, ValueError):
        needed = 0
    if needed <= 0:
        raise GuardError("LOCK_LEASE_BUDGET_INVALID",
                         f"조치 소요 상한을 해석할 수 없어 잠금 연장을 생략할 수 없습니다: {needed_sec!r}",
                         db_identifier=db_identifier)
    lease = min(needed + LOCK_LEASE_CLEANUP_MARGIN_SEC, LOCK_LEASE_MAX_SEC)
    if lease - needed < LOCK_LEASE_MIN_SPARE_SEC:
        raise GuardError("LOCK_LEASE_BUDGET_INSUFFICIENT",
                         f"적용 timeout({needed}s)에 최소 여유({LOCK_LEASE_MIN_SPARE_SEC}s)를 "
                         f"더하면 lease 상한({LOCK_LEASE_MAX_SEC}s)을 넘습니다. 조치를 실행하지 않습니다.",
                         db_identifier=db_identifier)

    table = _action_lock_table()
    key = f"lock#{db_identifier}#{action.upper()}"
    try:
        ddb = _ddb()
    except Exception as e:
        raise GuardError("LOCK_CLIENT_UNAVAILABLE",
                         f"조치 잠금 확인 클라이언트를 만들 수 없어 실행을 거부합니다: {e}",
                         db_identifier=db_identifier)
    start_mono = time.monotonic()
    start_wall = time.time()        # 초 미만 경과가 내림으로 숨지 않게 float 로 보존한다
    try:
        item = ddb.get_item(TableName=table, Key={"request_id": {"S": key}},
                            ConsistentRead=True).get("Item")
    except Exception as e:
        raise GuardError("LOCK_STATE_UNREADABLE",
                         f"조치 잠금 상태를 읽을 수 없어 실행을 거부합니다: {e}",
                         db_identifier=db_identifier)
    # 읽기 왕복 자체가 오래 걸렸을 수 있다 — 만료 판정은 '읽기가 끝난 시각'으로 다시 한다.
    #   (읽기 전 시각으로 판정하면 읽는 동안 만료된 잠금을 되살릴 수 있다.)
    #   wallclock 이 뒤로 가면 지연이 가려지므로, 시작 wall + monotonic 경과분과 비교해
    #   더 늦은 쪽을 현재시각으로 본다(보수적). 비교는 float 로 하고, DynamoDB 로 보내는
    #   :now/ttl_expire 만 정수화한다(:now 는 올림 — 더 보수적인 쪽).
    read_mono = time.monotonic()
    read_now = max(time.time(), start_wall + (read_mono - start_mono))
    read_wall = int(read_now) + (1 if read_now > int(read_now) else 0)
    if not item:
        raise GuardError("LOCK_LOST", "조치 잠금 레코드가 없습니다(만료·삭제). 조치를 실행하지 않습니다.",
                         db_identifier=db_identifier)
    if (item.get("owner_token") or {}).get("S") != owner_token:
        raise GuardError("LOCK_NOT_OWNED",
                         "조치 잠금 소유자가 바뀌었습니다. 조치를 실행하지 않습니다.",
                         db_identifier=db_identifier)
    rec_hash = (item.get("params_hash") or {}).get("S") or ""
    if not rec_hash or rec_hash != (params_hash_value or ""):
        raise GuardError("LOCK_PARAMS_MISMATCH",
                         "조치 잠금에 기록된 파라미터 해시와 실행 요청이 다릅니다. 조치를 실행하지 않습니다.",
                         db_identifier=db_identifier)
    try:
        current = int((item.get("ttl_expire") or {}).get("N"))
    except (TypeError, ValueError):
        raise GuardError("LOCK_STATE_UNREADABLE",
                         "조치 잠금 ttl_expire 를 해석할 수 없어 실행을 거부합니다.",
                         db_identifier=db_identifier)
    if current <= read_now:
        raise GuardError("LOCK_EXPIRED",
                         "조치 잠금이 이미 만료됐습니다(읽기 완료 시각 기준). 만료된 소유자로 "
                         "조치를 실행하지 않습니다.",
                         db_identifier=db_identifier)

    target = read_wall + lease
    # 기존 lease 가 이미 더 길면 줄이지 않는다. 그 경우에도 소유권·미만료 확인을 읽기 결과에만
    #   의존하지 않고, ttl_expire 를 바꾸지 않는 조건부 UpdateItem 으로 원자적으로 재확인한다
    #   (CAS: 관측한 ttl_expire 가 그대로일 때만 성공 — 경쟁 갱신/만료 후 재취득과 겹치지 않는다).
    extended = current < target
    effective = target if extended else current
    values = {":tok": {"S": owner_token}, ":ph": {"S": rec_hash},
              ":cur": {"N": str(current)}, ":now": {"N": str(read_wall)},
              ":t": {"N": str(read_wall)}}
    if extended:
        update_expr = "SET ttl_expire = :new, lease_extended_at = :t, lease_sec = :lease"
        values[":new"] = {"N": str(target)}
        values[":lease"] = {"N": str(lease)}
    else:
        update_expr = "SET lease_checked_at = :t"
    try:
        ddb.update_item(
            TableName=table, Key={"request_id": {"S": key}},
            UpdateExpression=update_expr,
            ConditionExpression=("owner_token = :tok AND params_hash = :ph "
                                 "AND ttl_expire = :cur AND ttl_expire > :now"),
            ExpressionAttributeValues=values)
    except Exception as e:
        mode = "EXTEND" if extended else "VERIFY_ONLY"
        if "ConditionalCheckFailed" in str(e):
            raise GuardError("LOCK_EXTEND_CONFLICT",
                             "잠금 연장/재확인 조건이 실패했습니다(소유자·해시 불일치, 만료, 경쟁 갱신). "
                             "조치를 실행하지 않습니다. 자동 재시도하지 않습니다.",
                             db_identifier=db_identifier, extend_mode=mode)
        raise GuardError("LOCK_EXTEND_UNDETERMINED",
                         f"잠금 연장/재확인 결과가 불명이라 조치를 실행하지 않습니다: {e}",
                         db_identifier=db_identifier, extend_mode=mode)

    # 조건식의 :now 는 '우리가 보낸 시각'이라 DynamoDB 서버의 현재시각과 원자적으로 비교되지
    #   않는다(DynamoDB 에 서버시간 비교 함수가 없다). 따라서 갱신이 늦게 적용돼 이미 만료된
    #   lease 를 되살렸을 가능성을 응답 후에 보수적으로 배제한다: 원래 ttl_expire(current)가
    #   왕복이 끝난 시각까지도 유효했어야 한다 — monotonic 경과분과 wallclock 두 축의 작은
    #   값으로 판정해, 시계 역행이 지연을 가리지 못하게 한다. 아니면 조치 SQL 을 보내지 않는다.
    #   이것은 보수적 거부이며, '만료 부활이 절대 불가능하다'는 증명이 아니다.
    done_mono = time.monotonic()
    done_now = max(time.time(), read_now + (done_mono - read_mono))
    original_remaining = min(current - read_now - (done_mono - read_mono),
                             current - done_now)
    if original_remaining <= 0:
        raise GuardError("LOCK_EXTEND_STALE",
                         f"잠금 연장 왕복({max(0, int(done_now - read_now))}s) 중 원래 보유시간이 "
                         f"만료됐습니다. 늦게 적용된 갱신으로 조치를 실행하지 않습니다.",
                         db_identifier=db_identifier,
                         extend_mode=("EXTEND" if extended else "VERIFY_ONLY"))

    # 응답이 돌아오기까지의 지연이 여유를 먹었을 수 있다 — 반환 직후 남은 lease 를 확인한다.
    #   monotonic 은 시계 조정에 흔들리지 않고, wallclock 은 ttl_expire 와 같은 축이다.
    #   둘 중 작은 값을 남은 lease 로 본다(무한 네트워크 지연은 이 검사로도 못 막는다 —
    #   지연이 lease 를 넘은 뒤 응답이 오면 LOCK_EXTEND_STALE/LOCK_LEASE_TOO_SHORT 로 막힌다).
    elapsed = max(0.0, done_mono - read_mono)
    remaining = int(min(effective - read_now - elapsed, effective - done_now))
    if remaining < needed + LOCK_LEASE_MIN_SPARE_SEC:
        raise GuardError("LOCK_LEASE_TOO_SHORT",
                         f"잠금 연장 후 남은 보유시간({remaining}s)이 적용 timeout({needed}s)+"
                         f"{LOCK_LEASE_MIN_SPARE_SEC}s 보다 짧습니다. 조치를 실행하지 않습니다.",
                         db_identifier=db_identifier)
    return {"ttl_expire": effective, "lease_remaining_sec": remaining, "lease_sec": lease,
            "needed_sec": needed, "extended": extended}


import contextvars as _contextvars

#: 같은 도구 호출에서 게이트가 마지막으로 통과시킨 정보(조치 리포트·저널이 사용). 호출 컨텍스트별 격리.
_LAST_GATE: "_contextvars.ContextVar[dict | None]" = _contextvars.ContextVar("aiops_last_gate", default=None)


def last_gate() -> dict | None:
    return _LAST_GATE.get()


def reset_last_gate() -> None:
    _LAST_GATE.set(None)


def _action_report_module():
    try:
        from security import action_report as _m
        return _m
    except ImportError:
        import importlib.util as _ilu
        _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "action_report.py")
        _spec = _ilu.spec_from_file_location("_action_guard_action_report", _p)
        _m = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_m)
        return _m


def _human_only_gate(engine: str, action: str, params: dict | None, db_identifier: str | None = None) -> None:
    """[HUMAN_EXECUTION_ONLY] 서비스 DB 구성/재시작/failover 는 어떤 모드·승인으로도 실행하지 않는다(fail-closed)."""
    try:
        from security.human_only_guard import check_violation
    except ImportError:  # 파일 단위 로드 폴백
        import importlib.util as _ilu
        _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "human_only_guard.py")
        _spec = _ilu.spec_from_file_location("_action_guard_human_only", _p)
        _m = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_m)
        check_violation = _m.check_violation
    violation = check_violation(engine, action, params)
    if violation:
        raise GuardError("HUMAN_EXECUTION_ONLY", violation["message"], db_identifier=db_identifier,
                         matched=violation["matched"])


def _apply_console_overlay(engine: str, action: str, decision: str, db_identifier: str | None) -> tuple[str, dict]:
    """콘솔 정책 오버레이(AIOPS_CONSOLE_POLICY_FILE)를 '제한 방향으로만' 적용한다.

    env 미설정이면 변화 없음. 설정됐는데 로드/검증 실패면 fail-closed(CONSOLE_POLICY_INVALID).
    report_only 로 제한되면 CONSOLE_POLICY_REPORT_ONLY 로 거부한다(권고만, 실행 없음).
    """
    overlay_set = bool(os.environ.get("AIOPS_CONSOLE_POLICY_FILE", "").strip())
    activity_set = bool(os.environ.get("AIOPS_ACTIVITY_POLICY_FILE", "").strip())
    if not overlay_set and not activity_set:
        return decision, {"applied": False}
    try:
        try:
            from security import console_policy as _cp
        except ImportError:
            import importlib.util as _ilu
            _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "console_policy.py")
            _spec = _ilu.spec_from_file_location("_action_guard_console_policy", _p)
            _cp = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_cp)
        info = {"applied": False}
        if overlay_set:
            result = _cp.apply_runtime_restriction(engine, action, decision)
            decision = result["decision"]
            info = {"applied": True, "overlay_mode": result.get("overlay_mode"),
                    "managed_default": result.get("managed_default"), "restricted": result.get("restricted")}
        if activity_set and decision != "REPORT_ONLY":
            act = _cp.apply_activity_restriction(engine, action, decision)
            decision = act["decision"]
            info.update({"applied": True, "activity_mode": act["activity_mode"],
                         "activity_restricted": act["restricted"]})
            if act["restricted"]:
                info["restricted"] = True
    except Exception as e:
        raise GuardError("CONSOLE_POLICY_INVALID",
                         f"콘솔 정책 오버레이를 적용할 수 없어 조치를 실행하지 않습니다: {e}",
                         db_identifier=db_identifier)
    if decision == "REPORT_ONLY":
        raise GuardError("CONSOLE_POLICY_REPORT_ONLY",
                         "콘솔 정책이 이 조치를 report_only(수동·상세 리포트)로 지정했습니다. 실행하지 않고 권고만 리포트합니다.",
                         db_identifier=db_identifier, overlay_mode=info.get("overlay_mode") or info.get("activity_mode"))
    return decision, info


def require_approval(engine: str, action: str, params: dict | None = None,
                     approval_id: str = "", db_identifier: str | None = None) -> dict:
    """읽기성이지만 실제 실행되는 진단(EXPLAIN ANALYZE 등) — 모드와 무관하게 실제 승인 레코드 소비 필수."""
    tgt = db_identifier or (current_target() or {}).get("db_identifier")
    if not tgt:
        raise GuardError("NO_TARGET", "대상 DB가 바인딩되지 않았습니다.")
    _human_only_gate(engine, action, params, tgt)
    # 콘솔 오버레이는 제한 방향으로만: report_only 면 승인 소비 전에 거부(승인 레코드 소진 없음).
    #   승인 필수(APPROVAL_REQUIRED)는 오버레이가 완화할 수 없다.
    _apply_console_overlay(engine, action, "APPROVAL_REQUIRED", tgt)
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


def scoped_params(engine: str, params: dict | None, db_identifier: str | None) -> dict | None:
    """조치 인자에, 이 조치가 실행될 데이터베이스를 더한다 (PostgreSQL 이고 결속에 database 가 있을 때만).

    PostgreSQL 은 접속한 데이터베이스 하나의 테이블만 바꾼다. 어느 데이터베이스인지가 승인 대상(params_hash)에
    들어가야 승인한 뒤 다른 데이터베이스로 바꿔 실행할 수 없다. workflow/src/actions.py 의 guard_params 가 만드는
    모양과 같다. database 가 없으면 인자는 그대로다 (해시도 전과 같다).
    """
    bound = current_target() or {}
    if _norm_engine(engine) == "postgresql" and bound.get("database") and bound.get("db_identifier") == db_identifier:
        return {**(params or {}), "database": bound["database"]}
    return params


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
    params = scoped_params(engine, params, tgt)
    _human_only_gate(engine, action, params, tgt)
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
    _base_decision = decision
    decision, _overlay_info = _apply_console_overlay(engine, action, decision, tgt)   # 제한 전용(완화 불가)
    if decision == "BLOCKED":
        raise GuardError("POLICY_BLOCKED", f"정책상 차단된 조치입니다: {action}", db_identifier=tgt)
    # 자동(AUTO) 조치는 사람 통제가 없으므로 사후 리포트 경로가 실제로 쓰일 때만 실행한다(fail-closed).
    #   승인 경로는 승인 소비가 사람 통제이므로 리포트를 best-effort 로 연다(기존 동작을 막지 않는다).
    _report_id = ""
    try:
        _rep = _action_report_module()
        _report_id = _rep.open_report(engine=engine, action=action, db_identifier=tgt, params_hash=phash,
                                      params=params, decision=decision, base_decision=_base_decision,
                                      overlay=_overlay_info, operation_mode=operation_mode(),
                                      approval_id=approval_id or "")
    except Exception as e:
        if decision == "AUTO":
            raise GuardError("POST_REPORT_UNAVAILABLE",
                             f"자동 조치의 사후 리포트를 기록할 수 없어 실행하지 않습니다: {type(e).__name__}",
                             db_identifier=tgt)
        _report_id = ""
    def _close_unexecuted(reason: str) -> None:
        if _report_id:
            _action_report_module().mark_blocked(_report_id, reason)
    # R4: 잠금을 먼저 잡고 승인을 소비 — 잠금 실패로 SQL 미실행인데 승인만 소진되는 경로 제거
    try:
        _lock_token = _acquire_action_lock(action, tgt, phash)  # R7-LOCK-002: 소유 토큰 보관
    except GuardError as _ge:
        _close_unexecuted(_ge.code)
        raise
    except Exception:
        _close_unexecuted("LOCK_ERROR")
        raise
    if decision != "AUTO":
        try:
            _consume_approval(approval_id, action, tgt, phash)
        except GuardError as _ge:
            _release_action_lock(action, tgt, _lock_token)
            _close_unexecuted(_ge.code)
            raise
        except Exception as e:   # R5: 서비스 예외도 잠금 해제 후 거부
            _release_action_lock(action, tgt, _lock_token)
            _close_unexecuted("APPROVAL_CHECK_FAILED")
            raise GuardError("APPROVAL_CHECK_FAILED", f"승인 확인 중 오류로 실행을 거부합니다: {e}", db_identifier=tgt)
    _gate = {"db_identifier": tgt, "decision": decision, "params_hash": phash, "approval_id": approval_id,
             "lock_token": _lock_token, "report_id": _report_id, "engine": engine, "action": action}
    _LAST_GATE.set({k: v for k, v in _gate.items() if k not in ("lock_token", "approval_id")})
    return _gate
