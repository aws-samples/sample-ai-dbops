"""
human_only_guard.py — 서비스 DB 자체 변경은 플랫폼이 "절대" 실행하지 않는다 (HUMAN_EXECUTION_ONLY)

적용 규칙 (사용자 확정 정책, 2026-10-24):
  서비스 DB 서버/클러스터의 **파라미터·설정 변경, 재시작, 페일오버**는
  report_only / auto_execute / 사람 승인(HITL) 중 어떤 경로로도 플랫폼이 실행하지 않는다.
  에이전트는 "권고"만 하고, 실제 적용은 고객이 직접 수행한다(승인 대행도 불가).

이 모듈은 그 판정의 단일 진실 소스(SSOT)다. 세 경계가 모두 이 모듈을 참조한다.
  1) security/action_guard.py  — require_action_allowed / require_approval 진입 즉시 차단
  2) policy/policy_engine.py   — 정책 판정에서 엔진·등급·시간과 무관하게 BLOCKED
  3) security/sql_validator.py — 읽기 전용 쿼리 검증에서 설정변경 구문을 명시 거부

범위에 **포함되지 않는** 것 (기존 정책 그대로 유지, 이 변경으로 새로 켜거나 끄지 않는다):
  - SQL 인덱스 생성/재구성(CREATE INDEX / REINDEX / ALTER ... ADD INDEX)
  - 세션 종료(KILL_SESSION / pg_terminate_backend)
  - VACUUM / ANALYZE / OPTIMIZE TABLE / 통계 갱신
  - 읽기 전용 진단(EXPLAIN, SHOW GLOBAL STATUS, SELECT @@global.*, pg_settings 조회 등)
  위 항목의 auto/approval/blocked 분류는 policy/action_policy.yaml 이 계속 결정한다.

한계 (과장 금지):
  - 이 모듈은 **에이전트 프로세스 안의 경계**다. 범용 샌드박스가 아니다.
  - DB 계정 권한·IAM 권한이 1차 방어이며, 이 모듈은 그 위의 2차 방어다.
  - 플랫폼 코드 밖(운영자 콘솔·CLI·고객 자체 자동화)의 실행은 막지 않는다.
  - 자유 형식 SQL 문자열 검사는 '알려진 설정변경 구문'을 잡는 것이며, 임의 난독화를
    모두 잡는다고 주장하지 않는다. 실행 경로의 1차 방어는 액션명 화이트리스트다.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

#: GuardError / 결과 dict 에 쓰는 고정 코드.
HUMAN_ONLY_CODE = "HUMAN_EXECUTION_ONLY"

#: 사람(고객)만 실행할 수 있는 조치의 표준 액션명.
#:   - RDS/Aurora, ElastiCache, DynamoDB 의 서버·클러스터 구성 변경 API
#:   - 엔진별 전역 설정 변경 SQL(SET GLOBAL / ALTER SYSTEM / sp_configure / CONFIG SET)
#:   - 재시작·정지·시작·페일오버·승격·스케일 변경
HUMAN_ONLY_ACTIONS = frozenset({
    # ── RDS / Aurora: 파라미터·설정 ──────────────────────────────────────────
    "MODIFY_DB_INSTANCE", "MODIFY_DB_CLUSTER",
    "MODIFY_DB_PARAMETER_GROUP", "MODIFY_DB_CLUSTER_PARAMETER_GROUP",
    "RESET_DB_PARAMETER_GROUP", "RESET_DB_CLUSTER_PARAMETER_GROUP",
    "MODIFY_CURRENT_DB_CLUSTER_CAPACITY", "MODIFY_DB_CLUSTER_ENDPOINT",
    "MODIFY_DB_PROXY", "APPLY_PENDING_MAINTENANCE_ACTION",
    "MODIFY_DB_INSTANCE_CLASS", "UPGRADE_ENGINE_VERSION",
    # ── RDS / Aurora: 재시작·정지·시작·페일오버·승격 ─────────────────────────
    "REBOOT_DB_INSTANCE", "REBOOT_DB_CLUSTER", "REBOOT_DB_SHARD_GROUP",
    "RESTART_DB_INSTANCE", "RESTART_SERVICE",
    "FAILOVER_DB_CLUSTER", "FAILOVER_GLOBAL_CLUSTER",
    "SWITCHOVER_GLOBAL_CLUSTER", "SWITCHOVER_READ_REPLICA", "SWITCHOVER_BLUE_GREEN_DEPLOYMENT",
    "PROMOTE_READ_REPLICA", "PROMOTE_READ_REPLICA_DB_CLUSTER",
    "STOP_DB_INSTANCE", "START_DB_INSTANCE", "STOP_DB_CLUSTER", "START_DB_CLUSTER",
    "DELETE_DB_INSTANCE", "DELETE_DB_CLUSTER",
    # ── ElastiCache (Redis/Valkey) ───────────────────────────────────────────
    "MODIFY_CACHE_CLUSTER", "MODIFY_REPLICATION_GROUP", "MODIFY_SERVERLESS_CACHE",
    "MODIFY_CACHE_PARAMETER_GROUP", "RESET_CACHE_PARAMETER_GROUP",
    "MODIFY_GLOBAL_REPLICATION_GROUP", "FAILOVER_GLOBAL_REPLICATION_GROUP",
    "REBOOT_CACHE_CLUSTER", "TEST_FAILOVER",
    "INCREASE_REPLICA_COUNT", "DECREASE_REPLICA_COUNT",
    "DELETE_CACHE_CLUSTER", "DELETE_REPLICATION_GROUP",
    "SCALE_UP", "SCALE_DOWN", "SCALE_INSTANCE",
    # MemoryDB(및 'DB/CACHE' 접두 없는 클러스터 API) 명칭 — 실제 쓰기 도구가 생기기 전에 선제 등록.
    "UPDATE_CLUSTER", "DELETE_CLUSTER", "FAILOVER_SHARD",
    "UPDATE_PARAMETER_GROUP", "RESET_PARAMETER_GROUP",
    # ── DynamoDB: 테이블 구성(항목 I/O 아님) ─────────────────────────────────
    "UPDATE_TABLE", "UPDATE_TIME_TO_LIVE", "UPDATE_CONTINUOUS_BACKUPS",
    "UPDATE_TABLE_REPLICA_AUTO_SCALING", "UPDATE_GLOBAL_TABLE",
    "UPDATE_GLOBAL_TABLE_SETTINGS",
    # ── 엔진 내부 전역 설정 변경 SQL/명령 ────────────────────────────────────
    "SET_GLOBAL", "SET_PERSIST", "SET_PERSIST_ONLY",
    "ALTER_SYSTEM", "ALTER_SYSTEM_SET", "ALTER_SYSTEM_RESET",
    "ALTER_DATABASE_SET", "ALTER_SERVER_CONFIGURATION",
    "SP_CONFIGURE", "RECONFIGURE", "DBCC_TRACEON", "DBCC_TRACEOFF",
    "CONFIG_SET", "CONFIG_REWRITE",
    "REPLICAOF", "SLAVEOF", "CLUSTER_FAILOVER",
    "SHUTDOWN", "STARTUP", "RESTART",
    "PG_RELOAD_CONF", "PG_PROMOTE", "PG_ROTATE_LOGFILE",
    "PG_WAL_REPLAY_PAUSE", "PG_WAL_REPLAY_RESUME",
    # ── OS/호스트 레벨(현재 코드에 경로 없음 — 선제 차단) ────────────────────
    "SSM_SEND_COMMAND", "SSM_START_SESSION", "SSM_START_AUTOMATION_EXECUTION",
    "SHELL_EXEC", "HOST_RESTART",
})

#: 조회성 접두 — 패턴 계층에서 제외한다(DESCRIBE_DB_PARAMETERS 등 읽기 액션 보호).
#:   정확 일치 계층은 이 예외와 무관하게 적용된다(위 목록은 전부 변경 액션이다).
_READ_ONLY_PREFIXES = (
    "GET_", "LIST_", "DESCRIBE", "SHOW", "EXPLAIN", "CHECK_", "COLLECT_",
    "DIAGNOSE", "QUERY_", "REPORT_", "RECOMMEND", "SUGGEST", "VERIFY_",
    "CAPTURE_", "COMPARE_", "BIND_", "REQUEST_APPROVAL",
)

#: 액션명 패턴 계층 — 신규/변형 액션명이 목록에 없더라도 fail-closed 로 잡는다.
#:   비교 대상은 squash_action() 결과(소문자 영숫자만)다.
_ACTION_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("parameter_group_mutation",
     re.compile(r"(modify|reset|apply|update|delete|create|copy)[a-z0-9]*parametergroup")),
    ("instance_or_cluster_config_mutation",
     re.compile(r"(modify|update)[a-z0-9]*(dbinstance|dbcluster|cachecluster|replicationgroup"
                r"|serverlesscache|globalcluster|globalreplicationgroup|dbproxy|clusterendpoint"
                r"|clustercapacity|instanceclass|engineversion)")),
    # MemoryDB 는 'DB/Cache' 접두가 없는 UpdateCluster/DeleteCluster 를 쓴다. 접두 고정으로
    #   modify/update/delete 로 시작하는 '클러스터' 변경만 잡는다(CLUSTER_TABLE 등 오탐 방지).
    ("bare_cluster_config_mutation",
     re.compile(r"^(modify|update|delete)[a-z0-9]*cluster([a-z0-9]*)?$")),
    ("failover_or_switchover", re.compile(r"(failover|switchover)")),
    ("restart", re.compile(r"(reboot|restart)")),
    ("shutdown_or_startup", re.compile(r"(shutdown|startup)")),
    ("promote_replica", re.compile(r"promote[a-z0-9]*replica")),
    ("stop_or_start_server", re.compile(r"^(stop|start)(db|cache)(instance|cluster)")),
    ("pending_maintenance", re.compile(r"applypendingmaintenance")),
    ("global_config_sql",
     re.compile(r"(setglobal|setpersist|altersystem|spconfigure|reconfigure"
                r"|dbcctraceon|dbcctraceoff|configset|configrewrite|alterserverconfiguration"
                r"|pgreloadconf|pgpromote|pgrotatelogfile|pgwalreplay)")),
    ("replication_role_change", re.compile(r"^(replicaof|slaveof)$")),
    ("table_config_mutation",
     re.compile(r"^(update|modify)[a-z0-9]*(timetolive|continuousbackups"
                r"|tablereplicaautoscaling|globaltablesettings|globaltable)$")),
    ("replica_count_change", re.compile(r"^(increase|decrease)replicacount$")),
    ("capacity_scaling", re.compile(r"^scale(up|down|instance|out|in)$")),
    ("ssm_or_shell", re.compile(r"^(ssm[a-z0-9]*|shellexec|hostrestart)$")),
)

#: SQL/명령 텍스트 계층 — 실행 경로(조치 게이트)에서 전체 본문을 검사한다.
_SQL_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("SET GLOBAL", re.compile(r"\bSET\s+GLOBAL\b")),
    ("SET @@GLOBAL", re.compile(r"\bSET\s+@@\s*GLOBAL\b")),
    ("SET PERSIST", re.compile(r"\bSET\s+PERSIST(_ONLY)?\b")),
    ("SET @@PERSIST", re.compile(r"\bSET\s+@@\s*PERSIST(_ONLY)?\b")),
    # Oracle 은 세션 종료(ALTER SYSTEM KILL/DISCONNECT SESSION)와 캐시 플러시
    #   (ALTER SYSTEM FLUSH SHARED_POOL/BUFFER_CACHE), CHECKPOINT 도 ALTER SYSTEM 구문이다.
    #   이들은 기존 정책(approval: KILL_SESSION / FLUSH_SHARED_POOL)에 속하므로 제외한다.
    #   그 외 ALTER SYSTEM(SET/RESET/SWITCH LOGFILE/QUIESCE/RESTRICTED SESSION 등)은 차단.
    ("ALTER SYSTEM",
     re.compile(r"\bALTER\s+SYSTEM\s+(?!KILL\b|DISCONNECT\b|FLUSH\b|CHECKPOINT\b)")),
    ("ALTER DATABASE ... SET", re.compile(r"\bALTER\s+DATABASE\b[^;]{0,200}?\bSET\b")),
    ("ALTER DATABASE mount/open", re.compile(r"\bALTER\s+DATABASE\s+(OPEN|MOUNT|CLOSE|DISMOUNT)\b")),
    ("ALTER SERVER CONFIGURATION", re.compile(r"\bALTER\s+SERVER\s+CONFIGURATION\b")),
    ("sp_configure", re.compile(r"\bSP_CONFIGURE\b")),
    ("RECONFIGURE", re.compile(r"\bRECONFIGURE\b")),
    ("DBCC TRACEON/TRACEOFF", re.compile(r"\bDBCC\s+TRACE(ON|OFF)\b")),
    ("CONFIG SET/REWRITE", re.compile(r"\bCONFIG\s+(SET|REWRITE)\b")),
    ("REPLICAOF/SLAVEOF", re.compile(r"^\s*(REPLICAOF|SLAVEOF)\b")),
    ("CLUSTER FAILOVER", re.compile(r"\bCLUSTER\s+FAILOVER\b")),
    ("FAILOVER", re.compile(r"^\s*FAILOVER\b")),
    ("SHUTDOWN", re.compile(r"^\s*SHUTDOWN\b|\bSHUTDOWN\s+(IMMEDIATE|ABORT|TRANSACTIONAL|WITH)\b")),
    ("STARTUP", re.compile(r"^\s*STARTUP\b")),
    ("RESTART", re.compile(r"^\s*RESTART\b")),
    ("pg_reload_conf()", re.compile(r"\bPG_RELOAD_CONF\s*\(")),
    ("pg_promote()", re.compile(r"\bPG_PROMOTE\s*\(")),
    ("pg_rotate_logfile()", re.compile(r"\bPG_ROTATE_LOGFILE\s*\(")),
    ("pg_wal_replay_pause/resume()", re.compile(r"\bPG_WAL_REPLAY_(PAUSE|RESUME)\s*\(")),
)

#: leading_only=True 에서 쓰는 '구문 선두' 패턴.
#:   읽기 전용 검증 경로(validate_single_read_query)는 리터럴 안의 문자열을 오탐하지 않도록
#:   구문의 첫 토큰부터만 판정한다. SELECT/WITH/EXPLAIN/SHOW 로 시작하는 쿼리는 영향 없다.
_SQL_LEADING_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("SET GLOBAL", re.compile(r"^SET\s+(@@\s*)?GLOBAL\b")),
    ("SET PERSIST", re.compile(r"^SET\s+(@@\s*)?PERSIST(_ONLY)?\b")),
    ("ALTER SYSTEM",
     re.compile(r"^ALTER\s+SYSTEM\s+(?!KILL\b|DISCONNECT\b|FLUSH\b|CHECKPOINT\b)")),
    ("ALTER DATABASE ... SET", re.compile(r"^ALTER\s+DATABASE\b[^;]{0,200}?\bSET\b")),
    ("ALTER DATABASE mount/open", re.compile(r"^ALTER\s+DATABASE\s+(OPEN|MOUNT|CLOSE|DISMOUNT)\b")),
    ("ALTER SERVER CONFIGURATION", re.compile(r"^ALTER\s+SERVER\s+CONFIGURATION\b")),
    ("sp_configure", re.compile(r"^(EXEC(UTE)?\s+)?SP_CONFIGURE\b")),
    ("RECONFIGURE", re.compile(r"^RECONFIGURE\b")),
    ("DBCC TRACEON/TRACEOFF", re.compile(r"^DBCC\s+TRACE(ON|OFF)\b")),
    ("CONFIG SET/REWRITE", re.compile(r"^CONFIG\s+(SET|REWRITE)\b")),
    ("REPLICAOF/SLAVEOF", re.compile(r"^(REPLICAOF|SLAVEOF)\b")),
    ("CLUSTER FAILOVER", re.compile(r"^CLUSTER\s+FAILOVER\b")),
    ("FAILOVER", re.compile(r"^FAILOVER\b")),
    ("SHUTDOWN", re.compile(r"^SHUTDOWN\b")),
    ("STARTUP", re.compile(r"^STARTUP\b")),
    ("RESTART", re.compile(r"^RESTART\b")),
)

#: MySQL '실행되는 주석'(/*! ... */, /*!50700 ... */). 일반 주석처럼 지우면 내부 구문이
#:   검사에서 사라져 우회가 된다. 따라서 내용을 '펼쳐서' 살려둔 뒤 일반 주석만 제거한다.
#: 서버 상태를 바꾸는 '함수 호출' — SELECT 로 감싸도 실제로 설정 reload/승격이 일어난다.
#:   구문 선두 판정(읽기 경로)에서도 위치와 무관하게 적용한다.
_SQL_FUNC_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("pg_reload_conf()", re.compile(r"\bPG_RELOAD_CONF\s*\(")),
    ("pg_promote()", re.compile(r"\bPG_PROMOTE\s*\(")),
    ("pg_rotate_logfile()", re.compile(r"\bPG_ROTATE_LOGFILE\s*\(")),
    ("pg_wal_replay_pause/resume()", re.compile(r"\bPG_WAL_REPLAY_(PAUSE|RESUME)\s*\(")),
)

_COMMENT_EXEC = re.compile(r"/\*!\d*(.*?)\*/", re.DOTALL)
_COMMENT_BLOCK = re.compile(r"/\*.*?\*/", re.DOTALL)
_COMMENT_LINE = re.compile(r"--[^\n]*")
#: 문자열 리터럴 — 구문 선두 판정 시 리터럴 안의 ';' 로 분할이 틀어지는 것을 막기 위해 제거한다.
_STRING_LITERAL = re.compile(r"'(?:''|\\.|[^'])*'|\"(?:\"\"|\\.|[^\"])*\"")
_WS = re.compile(r"\s+")

REMEDIATION = (
    "서비스 DB 서버/클러스터의 파라미터·설정 변경, 재시작, 페일오버는 플랫폼이 실행하지 않습니다"
    "(auto_execute·사람 승인 모두 포함). 변경 항목·값·영향·검증·롤백 절차를 리포트로 제시하고,"
    " 적용은 고객이 직접 수행하십시오."
)


#: AWS 서비스 접두(IAM 액션 표기 rds:StopDBInstance, memorydb.UpdateCluster,
#:   MemoryDB_UpdateCluster 등). squash 전에 떼어내지 않으면 접두가 붙은 철자가
#:   '^(modify|update|stop|...)' 앵커 패턴을 모두 빗나간다.
_SERVICE_PREFIXES = (
    "rds", "aurora", "elasticache", "memorydb", "dynamodb", "ddb", "ssm",
    "redis", "valkey", "docdb", "neptune", "aws", "amazon", "awscli", "boto3",
)
_SERVICE_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(_SERVICE_PREFIXES) + r")[\s:._\-/]+", re.IGNORECASE)


def strip_service_prefix(action: Any) -> str:
    """'rds:StopDBInstance' → 'StopDBInstance'. 접두가 중첩돼도 반복 제거한다."""
    text = str(action or "").strip()
    for _ in range(4):
        stripped = _SERVICE_PREFIX_RE.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    return text


def squash_action(action: Any) -> str:
    """액션명을 비교용 정규형(소문자 영숫자만)으로 바꾼다.

    MODIFY_DB_PARAMETER_GROUP / modify-db-parameter-group / ModifyDBParameterGroup /
    "  MODIFY DB PARAMETER GROUP " / "rds:ModifyDBParameterGroup" 이 모두 같은 값이 된다.
    """
    return re.sub(r"[^a-z0-9]", "", strip_service_prefix(action).lower())


def _normalize_sql(sql_text: Any) -> str:
    """주석 제거 + 공백 정규화 + 대문자화. 주석·개행으로 키워드를 쪼개는 우회를 막는다.

    MySQL 실행 주석(/*!50700 SET GLOBAL ... */)은 서버가 실제로 실행하므로 제거하지 않고
    내용을 펼친다. 그 뒤 일반 블록/라인 주석만 제거한다.
    """
    text = str(sql_text or "")
    for _ in range(3):  # 중첩 실행주석 대비(유한 반복)
        unwrapped = _COMMENT_EXEC.sub(r" \1 ", text)
        if unwrapped == text:
            break
        text = unwrapped
    text = _COMMENT_BLOCK.sub(" ", text)
    text = _COMMENT_LINE.sub(" ", text)
    return _WS.sub(" ", text).strip().upper()


def _leading_segments(norm: str) -> list[str]:
    """정규화된 SQL 을 '구문 단위'로 쪼갠다(스택드 구문 우회 차단).

    문자열 리터럴을 먼저 제거해 리터럴 속 ';' 로 분할이 어긋나지 않게 한다.
    """
    stripped = _STRING_LITERAL.sub(" '' ", norm)
    return [seg.strip() for seg in stripped.split(";") if seg.strip()]


def is_human_only_action(action: Any) -> bool:
    """액션명이 '사람만 실행' 대상이면 True."""
    return human_only_action_reason(action) is not None


def human_only_action_reason(action: Any) -> str | None:
    """사람만 실행 대상이면 사유 라벨, 아니면 None."""
    squashed = squash_action(action)
    if not squashed:
        return None
    if squashed in _SQUASHED_ACTIONS:
        return "action_listed"
    upper = strip_service_prefix(action).strip().upper()
    if upper.startswith(_READ_ONLY_PREFIXES):
        return None
    for label, pattern in _ACTION_PATTERNS:
        if pattern.search(squashed):
            return label
    return None


def check_sql_human_only(sql_text: Any, leading_only: bool = False) -> dict:
    """SQL/명령 텍스트에 설정변경·재시작·페일오버 구문이 있는지 검사한다.

    Args:
        sql_text: 검사할 텍스트.
        leading_only: True 면 '구문 선두'만 본다(읽기 검증 경로의 오탐 방지).
                      False 면 본문 전체를 본다(실행 경로, fail-closed).

    Returns:
        {"human_only": bool, "matched": [라벨, ...]}
    """
    norm = _normalize_sql(sql_text)
    if not norm:
        return {"human_only": False, "matched": []}
    if not leading_only:
        matched = [label for label, pattern in _SQL_PATTERNS if pattern.search(norm)]
        # SHUTDOWN/STARTUP/RESTART/FAILOVER 등 '^' 고정 패턴은 "SELECT 1; SHUTDOWN"
        #   처럼 뒤쪽 구문에 오면 빗나간다. 구문 단위 선두 검사도 함께 적용(fail-closed).
        for segment in _leading_segments(norm):
            for label, pattern in _SQL_LEADING_PATTERNS:
                if pattern.search(segment) and label not in matched:
                    matched.append(label)
        return {"human_only": bool(matched), "matched": matched}
    # leading_only: 모든 구문(;로 분리)의 '선두'를 각각 본다. 첫 구문만 보면
    #   "SELECT 1; SET GLOBAL x=1" 같은 스택드 구문으로 우회할 수 있다.
    matched = [label for label, pattern in _SQL_FUNC_PATTERNS if pattern.search(norm)]
    for segment in _leading_segments(norm):
        for label, pattern in _SQL_LEADING_PATTERNS:
            if pattern.search(segment) and label not in matched:
                matched.append(label)
    return {"human_only": bool(matched), "matched": matched}


#: 파라미터 스캔 한계. 한계를 넘으면 '검사하지 못했다'는 뜻이므로 조용히 통과시키지 않고
#:   스캔 한계 초과 자체를 위반으로 돌린다(fail-closed). 정상 조치 파라미터는 수 KB 미만이다.
MAX_SCAN_TEXT_CHARS = 200_000
MAX_SCAN_DEPTH = 12
SCAN_LIMIT_LABEL = "scan_limit_exceeded"


def _iter_strings(node: Any, depth: int = 0) -> Iterable[str]:
    """dict/list/tuple 중첩 구조에서 문자열만 모은다(파라미터 안에 숨긴 SQL 탐지용).

    깊이 한계를 넘으면 SCAN_LIMIT_LABEL 센티넬을 내보낸다(미검사 구간을 숨기지 않는다).
    """
    if depth > MAX_SCAN_DEPTH:
        yield "\x00" + SCAN_LIMIT_LABEL
        return
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(value, depth + 1)
    elif isinstance(node, (list, tuple, set)):
        for item in node:
            yield from _iter_strings(item, depth + 1)


def check_violation(engine: Any, action: Any, params: Any = None) -> dict | None:
    """사람만 실행 대상이면 위반 정보 dict, 아니면 None.

    액션명(정확 일치 + 패턴)과 파라미터에 담긴 SQL/명령 문자열을 함께 본다.
    호출부(action_guard / policy_engine)가 이 결과로 차단한다.
    """
    reason = human_only_action_reason(action)
    matched: list[str] = []
    if reason:
        matched.append("action:" + reason)
    for text in _iter_strings(params):
        if text == "\x00" + SCAN_LIMIT_LABEL:
            matched.append("params:" + SCAN_LIMIT_LABEL + ":depth")
            continue
        if len(text) > MAX_SCAN_TEXT_CHARS:
            # 잘라서 검사하면 뒤쪽에 숨긴 구문을 통과시킨다 → 길이 초과 자체를 거부한다.
            matched.append("params:" + SCAN_LIMIT_LABEL + ":length")
            continue
        hit = check_sql_human_only(text)
        if hit["human_only"]:
            matched.extend("sql:" + label for label in hit["matched"])
    if not matched:
        return None
    # 중복 라벨 제거(순서 보존)
    seen: set[str] = set()
    unique = [label for label in matched if not (label in seen or seen.add(label))]
    return {
        "code": HUMAN_ONLY_CODE,
        "engine": str(engine or ""),
        "action": str(action or ""),
        "matched": unique,
        "remediation": REMEDIATION,
        "message": (f"'{action}' 은 서비스 DB 자체(파라미터/설정/재시작/페일오버) 변경에 해당하여 "
                    f"플랫폼이 실행하지 않습니다(사람 직접 실행 전용). 근거: {', '.join(unique)}. "
                    + REMEDIATION),
    }


_SQUASHED_ACTIONS = frozenset(squash_action(a) for a in HUMAN_ONLY_ACTIONS)

__all__ = [
    "HUMAN_ONLY_CODE",
    "HUMAN_ONLY_ACTIONS",
    "REMEDIATION",
    "squash_action",
    "strip_service_prefix",
    "MAX_SCAN_TEXT_CHARS",
    "MAX_SCAN_DEPTH",
    "SCAN_LIMIT_LABEL",
    "is_human_only_action",
    "human_only_action_reason",
    "check_sql_human_only",
    "check_violation",
]
