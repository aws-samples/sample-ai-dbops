"""
Multi-DB SQL Identifier Validator.

엔진별 식별자(identifier) 검증을 수행합니다.
SQL Injection을 방지하기 위해 모든 사용자 입력 식별자를 검증합니다.

- PostgreSQL: psycopg2.sql 모듈 기반 (identifier quoting)
- MySQL: backtick (`) 기반 이스케이프
- SQL Server: bracket ([]) 기반 이스케이프
- Redis: 키 이름 검증 (특수문자 제한)
"""

from __future__ import annotations

import re
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────

# 식별자 최대 길이 (엔진별)
MAX_IDENTIFIER_LENGTH = {
    "postgresql": 63,
    "mysql": 64,
    "sqlserver": 128,
    "oracle": 128,
    "redis": 512,
}

# 허용되는 식별자 패턴 (기본 — 엄격 모드)
# 영문, 숫자, 언더스코어만 허용 (첫 문자는 영문/언더스코어)
STRICT_IDENTIFIER_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

# 확장 패턴 (한글, 유니코드 포함 가능)
EXTENDED_IDENTIFIER_PATTERN = re.compile(r"^[\w][\w\d]*$", re.UNICODE)

# 금지 키워드 (SQL injection 시도 탐지)
FORBIDDEN_PATTERNS = [
    r"--",           # SQL 주석
    r"/\*",          # 블록 주석 시작
    r"\*/",          # 블록 주석 끝
    r";",            # 구문 종료
    r"'",            # 문자열 리터럴
    r"\\",           # 백슬래시
    r"\x00",         # NULL 바이트
    r"DROP\s",       # DROP 명령
    r"DELETE\s",     # DELETE 명령
    r"INSERT\s",     # INSERT 명령
    r"UPDATE\s",     # UPDATE 명령
    r"EXEC\s",       # EXEC 명령
    r"xp_",          # SQL Server extended stored proc
]

FORBIDDEN_REGEX = re.compile("|".join(FORBIDDEN_PATTERNS), re.IGNORECASE)


# ─────────────────────────────────────────────────────────────────────
# Exceptions
# ─────────────────────────────────────────────────────────────────────


class InvalidIdentifierError(ValueError):
    """유효하지 않은 식별자 예외."""

    def __init__(self, identifier: str, reason: str, engine: str = "generic"):
        self.identifier = identifier
        self.reason = reason
        self.engine = engine
        super().__init__(
            f"Invalid identifier for {engine}: '{identifier}' — {reason}"
        )


# ─────────────────────────────────────────────────────────────────────
# PostgreSQL Identifier Validation
# ─────────────────────────────────────────────────────────────────────


def validate_identifier(identifier: str, max_length: int | None = None) -> str:
    """PostgreSQL 식별자 검증.

    psycopg2.sql.Identifier와 호환되는 안전한 식별자인지 확인합니다.

    Args:
        identifier: 검증할 식별자 문자열.
        max_length: 최대 길이 (기본: 63).

    Returns:
        검증 통과된 식별자 (원본 그대로).

    Raises:
        InvalidIdentifierError: 유효하지 않은 식별자.
    """
    _max = max_length or MAX_IDENTIFIER_LENGTH["postgresql"]

    if not identifier:
        raise InvalidIdentifierError(identifier, "Empty identifier", "postgresql")

    if len(identifier) > _max:
        raise InvalidIdentifierError(
            identifier,
            f"Exceeds max length ({len(identifier)} > {_max})",
            "postgresql",
        )

    # 금지 패턴 확인
    if FORBIDDEN_REGEX.search(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Contains forbidden pattern (possible SQL injection)",
            "postgresql",
        )

    # 기본 패턴 확인
    if not STRICT_IDENTIFIER_PATTERN.match(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Must start with letter/underscore, contain only [a-zA-Z0-9_]",
            "postgresql",
        )

    return identifier


def quote_identifier_pg(identifier: str) -> str:
    """PostgreSQL 식별자를 안전하게 quote합니다.

    psycopg2.sql.Identifier 사용을 권장하지만,
    문자열 수준에서도 안전한 quoting을 제공합니다.

    Args:
        identifier: 검증된 식별자.

    Returns:
        큰따옴표로 감싸고 내부 큰따옴표를 이스케이프한 문자열.
    """
    validate_identifier(identifier)
    # 내부 큰따옴표 이스케이프
    escaped = identifier.replace('"', '""')
    return f'"{escaped}"'


# ─────────────────────────────────────────────────────────────────────
# MySQL Identifier Validation
# ─────────────────────────────────────────────────────────────────────


def validate_identifier_mysql(identifier: str, max_length: int | None = None) -> str:
    """MySQL 식별자 검증.

    backtick (`) 이스케이프 호환 식별자인지 확인합니다.

    Args:
        identifier: 검증할 식별자 문자열.
        max_length: 최대 길이 (기본: 64).

    Returns:
        검증 통과된 식별자.

    Raises:
        InvalidIdentifierError: 유효하지 않은 식별자.
    """
    _max = max_length or MAX_IDENTIFIER_LENGTH["mysql"]

    if not identifier:
        raise InvalidIdentifierError(identifier, "Empty identifier", "mysql")

    if len(identifier) > _max:
        raise InvalidIdentifierError(
            identifier,
            f"Exceeds max length ({len(identifier)} > {_max})",
            "mysql",
        )

    # 금지 패턴 확인
    if FORBIDDEN_REGEX.search(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Contains forbidden pattern (possible SQL injection)",
            "mysql",
        )

    # MySQL은 backtick 자체를 포함할 수 없음
    if "`" in identifier:
        raise InvalidIdentifierError(
            identifier,
            "Contains backtick character",
            "mysql",
        )

    # 기본 패턴 확인
    if not STRICT_IDENTIFIER_PATTERN.match(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Must start with letter/underscore, contain only [a-zA-Z0-9_]",
            "mysql",
        )

    return identifier


def quote_identifier_mysql(identifier: str) -> str:
    """MySQL 식별자를 backtick으로 안전하게 quote합니다.

    Args:
        identifier: 검증된 식별자.

    Returns:
        backtick으로 감싼 식별자 문자열.
    """
    validate_identifier_mysql(identifier)
    # 내부 backtick 이스케이프 (`` → ``)
    escaped = identifier.replace("`", "``")
    return f"`{escaped}`"


# ─────────────────────────────────────────────────────────────────────
# SQL Server Identifier Validation
# ─────────────────────────────────────────────────────────────────────


def validate_identifier_mssql(identifier: str, max_length: int | None = None) -> str:
    """SQL Server 식별자 검증.

    bracket ([]) 이스케이프 호환 식별자인지 확인합니다.

    Args:
        identifier: 검증할 식별자 문자열.
        max_length: 최대 길이 (기본: 128).

    Returns:
        검증 통과된 식별자.

    Raises:
        InvalidIdentifierError: 유효하지 않은 식별자.
    """
    _max = max_length or MAX_IDENTIFIER_LENGTH["sqlserver"]

    if not identifier:
        raise InvalidIdentifierError(identifier, "Empty identifier", "sqlserver")

    if len(identifier) > _max:
        raise InvalidIdentifierError(
            identifier,
            f"Exceeds max length ({len(identifier)} > {_max})",
            "sqlserver",
        )

    # 금지 패턴 확인
    if FORBIDDEN_REGEX.search(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Contains forbidden pattern (possible SQL injection)",
            "sqlserver",
        )

    # MSSQL bracket 문자 확인
    if "]" in identifier and "]]" not in identifier:
        raise InvalidIdentifierError(
            identifier,
            "Contains unescaped closing bracket",
            "sqlserver",
        )

    # 기본 패턴 확인
    if not STRICT_IDENTIFIER_PATTERN.match(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Must start with letter/underscore, contain only [a-zA-Z0-9_]",
            "sqlserver",
        )

    return identifier


def quote_identifier_mssql(identifier: str) -> str:
    """SQL Server 식별자를 bracket으로 안전하게 quote합니다.

    Args:
        identifier: 검증된 식별자.

    Returns:
        bracket으로 감싼 식별자 문자열.
    """
    validate_identifier_mssql(identifier)
    # 내부 ] → ]] 이스케이프
    escaped = identifier.replace("]", "]]")
    return f"[{escaped}]"


# ─────────────────────────────────────────────────────────────────────
# Oracle Identifier Validation
# ─────────────────────────────────────────────────────────────────────


def validate_identifier_oracle(identifier: str, max_length: int | None = None) -> str:
    """Oracle 식별자 검증.

    Oracle 표준 식별자(비인용)는 영문자로 시작, 영문/숫자/_/$/# 허용, 최대 128바이트
    (12.2+ 기준, 이전 30바이트). 여기서는 엄격 모드([a-zA-Z_][a-zA-Z0-9_]*)로 검증하고
    큰따옴표 인용 식별자는 허용하지 않습니다(주입 방지).

    Args:
        identifier: 검증할 식별자 문자열.
        max_length: 최대 길이 (기본: 128).

    Returns:
        검증 통과된 식별자.

    Raises:
        InvalidIdentifierError: 유효하지 않은 식별자.
    """
    _max = max_length or MAX_IDENTIFIER_LENGTH.get("oracle", 128)

    if not identifier:
        raise InvalidIdentifierError(identifier, "Empty identifier", "oracle")

    if len(identifier) > _max:
        raise InvalidIdentifierError(
            identifier,
            f"Exceeds max length ({len(identifier)} > {_max})",
            "oracle",
        )

    # 금지 패턴 확인
    if FORBIDDEN_REGEX.search(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Contains forbidden pattern (possible SQL injection)",
            "oracle",
        )

    # 기본 패턴 확인 (엄격 모드)
    if not STRICT_IDENTIFIER_PATTERN.match(identifier):
        raise InvalidIdentifierError(
            identifier,
            "Must start with letter/underscore, contain only [a-zA-Z0-9_]",
            "oracle",
        )

    return identifier


def quote_identifier_oracle(identifier: str) -> str:
    """Oracle 식별자를 큰따옴표로 안전하게 quote합니다.

    Args:
        identifier: 검증된 식별자.

    Returns:
        큰따옴표로 감싼 식별자 문자열.
    """
    validate_identifier_oracle(identifier)
    escaped = identifier.replace('"', '""')
    return f'"{escaped}"'


# ─────────────────────────────────────────────────────────────────────
# Redis Key Validation
# ─────────────────────────────────────────────────────────────────────


def validate_redis_key(key: str, max_length: int | None = None) -> str:
    """Redis 키 이름 검증.

    Args:
        key: 검증할 키 이름.
        max_length: 최대 길이 (기본: 512).

    Returns:
        검증 통과된 키 이름.

    Raises:
        InvalidIdentifierError: 유효하지 않은 키.
    """
    _max = max_length or MAX_IDENTIFIER_LENGTH["redis"]

    if not key:
        raise InvalidIdentifierError(key, "Empty key", "redis")

    if len(key) > _max:
        raise InvalidIdentifierError(
            key,
            f"Exceeds max length ({len(key)} > {_max})",
            "redis",
        )

    # NULL 바이트 금지
    if "\x00" in key:
        raise InvalidIdentifierError(key, "Contains NULL byte", "redis")

    # 공백만으로 구성된 키 금지
    if key.strip() == "":
        raise InvalidIdentifierError(key, "Key is blank/whitespace only", "redis")

    return key


# ─────────────────────────────────────────────────────────────────────
# Universal Validator (Factory)
# ─────────────────────────────────────────────────────────────────────


def validate_identifier_for_engine(engine: str, identifier: str) -> str:
    """엔진에 맞는 식별자 검증 함수를 호출합니다.

    Args:
        engine: DB 엔진 (aurora-postgresql, aurora-mysql, sqlserver, redis).
        identifier: 검증할 식별자.

    Returns:
        검증 통과된 식별자.

    Raises:
        InvalidIdentifierError: 유효하지 않은 식별자.
        ValueError: 지원하지 않는 엔진.
    """
    engine_map = {
        "aurora-postgresql": validate_identifier,
        "postgresql": validate_identifier,
        "aurora-mysql": validate_identifier_mysql,
        "mysql": validate_identifier_mysql,
        "sqlserver": validate_identifier_mssql,
        "oracle": validate_identifier_oracle,
        "rds-oracle": validate_identifier_oracle,
        "redis": validate_redis_key,
    }

    validator = engine_map.get(engine)
    if validator is None:
        raise ValueError(f"Unsupported engine: {engine}")

    return validator(identifier)


# ───────────────────────────────────────────────────────────────────────
# SQL Injection Detection
# ───────────────────────────────────────────────────────────────────────

# SQL Injection 위험 패턴들
_INJECTION_PATTERNS = [
    # 주석을 이용한 공격
    re.compile(r"(?<!')--\s"),  # '--' followed by whitespace, outside quotes
    re.compile(r"/\*"),
    # 세미콜론으로 다중 문장
    re.compile(r";\s*\b(DROP|ALTER|DELETE|UPDATE|INSERT|CREATE|TRUNCATE|GRANT|REVOKE)\b", re.IGNORECASE),
    # UNION 기반 injection
    re.compile(r"\bUNION\b\s+\bALL\b\s+\bSELECT\b", re.IGNORECASE),
    re.compile(r"\bUNION\b\s+\bSELECT\b", re.IGNORECASE),
    # 시스템 함수 호출
    re.compile(r"\b(pg_sleep|pg_read_file|pg_ls_dir|lo_import|lo_export)\b", re.IGNORECASE),
    # COPY 명령
    re.compile(r"\bCOPY\b\s+\bTO\b", re.IGNORECASE),
    re.compile(r"\bCOPY\b\s+\bFROM\b", re.IGNORECASE),
    # 권한 변경
    re.compile(r"\b(GRANT|REVOKE)\b", re.IGNORECASE),
    # 테이블/스키마 변경
    re.compile(r"\b(DROP|TRUNCATE)\b\s+\b(TABLE|SCHEMA|DATABASE|INDEX|FUNCTION)\b", re.IGNORECASE),
]


def check_injection_patterns(sql_text: str) -> dict:
    """SQL 문에서 injection 위험 패턴을 탐지합니다.

    Args:
        sql_text: 검증할 SQL 문.

    Returns:
        검증 결과:
        {
            "safe": True | False,
            "threats_found": [...],
            "risk_level": "NONE" | "MEDIUM" | "HIGH"
        }
    """
    if not sql_text or not sql_text.strip():
        return {
            "safe": False,
            "threats_found": ["empty_sql"],
            "risk_level": "HIGH",
        }

    threats_found = []

    for pattern in _INJECTION_PATTERNS:
        match = pattern.search(sql_text)
        if match:
            threats_found.append({
                "pattern": pattern.pattern,
                "matched": match.group(0),
                "position": match.start(),
            })

    if threats_found:
        risk_level = "HIGH" if len(threats_found) >= 2 else "MEDIUM"
        return {
            "safe": False,
            "threats_found": threats_found,
            "risk_level": risk_level,
        }

    return {
        "safe": True,
        "threats_found": [],
        "risk_level": "NONE",
    }


def check_sql_injection(sql_text: str) -> dict:
    """SQL injection을 확인하고, 발견 시 예외를 발생시킵니다.

    다른 모듈에서 간단히 호출하기 위한 래퍼입니다.

    Args:
        sql_text: 검증할 SQL 문.

    Returns:
        검증 결과 dict: {"safe": True, "threats_found": [], "risk_level": "NONE"}

    Raises:
        ValueError: injection 패턴이 발견된 경우.
    """
    result = check_injection_patterns(sql_text)
    if not result["safe"]:
        threats = [t["matched"] for t in result["threats_found"]]
        raise ValueError(
            f"SQL injection pattern detected: {threats}. "
            f"Risk level: {result['risk_level']}"
        )
    return result

# =============================================================================
# [PY-C1/C2] 단일 읽기 전용 쿼리 검증 — PostgreSQL 공식 파서(pglast/libpg_query) 기반
# =============================================================================
# 정규식/문자열 제거 방식은 리터럴 안의 '--' 를 주석으로 오인하는 등 근본 한계가 있어
# (예: "SELECT '--x'; SELECT 2" 를 단일문으로 오판) 주 방어로 쓸 수 없다.
# 따라서 실제 PostgreSQL 파서(pglast = libpg_query 래퍼)로 AST 를 만들어:
#   (1) statement 가 정확히 1개인지 (리터럴 안의 ';' 는 파서가 올바르게 무시)
#   (2) 그 statement 가 SELECT(SelectStmt) 인지 — WITH 는 SelectStmt.withClause 로 표현됨
#   (3) SELECT ... INTO (SelectStmt.intoClause) 는 테이블 생성이므로 거부
#   (4) AST 전체(중첩 리스트/튜플 포함)에 데이터변경 노드가 없는지
#   (5) 호출 함수가 부작용 허용목록 밖(블랙리스트/위험 prefix)이 아닌지
# 를 검사한다. 파서를 쓸 수 없으면(pglast 미설치/파싱 예외) fail-closed 로 '거부'한다.
# 서버측 read-only 트랜잭션 + statement_timeout 은 추가(이중) 방어이지 유일 방어가 아니다.
# =============================================================================

# 부작용/위험 함수 — SELECT 문맥에서도 서버 상태를 바꾸거나 외부 I/O 를 일으킴. 호출 시 거부.
_SIDE_EFFECT_FUNCS = frozenset({
    "pg_notify", "pg_sleep", "pg_sleep_for", "pg_sleep_until",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file",
    "lo_import", "lo_export", "lo_unlink",
    "dblink", "dblink_exec", "dblink_connect", "dblink_connect_u",
    "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf", "pg_rotate_logfile", "pg_switch_wal", "pg_create_restore_point",
    "pg_log_backend_memory_contexts",
    "set_config", "pg_logical_emit_message",
    "nextval", "setval",  # 시퀀스 상태 변경
    "query_to_xml", "query_to_xml_and_xmlschema",  # 임의 SQL 문자열 실행
    "pg_import_system_collations", "pg_replication_origin_create",
    "pg_create_logical_replication_slot", "pg_drop_replication_slot",
    "pg_create_physical_replication_slot",
    "pg_promote", "pg_wal_replay_pause", "pg_wal_replay_resume",
})

# 위험 함수 '접두' 패턴 — advisory lock 계열 등 변형이 많아 접두로 포괄 차단한다.
#   pg_advisory_lock / pg_advisory_lock_shared / pg_try_advisory_lock /
#   pg_try_advisory_lock_shared / pg_advisory_xact_lock(_shared) / pg_advisory_unlock(_all) 등 전부.
_SIDE_EFFECT_PREFIXES = (
    "pg_advisory_",
    "pg_try_advisory_",
    "dblink",
    "lo_",
)

# [PY-C1/C2] Aurora/RDS PostgreSQL 전용 외부작용 스키마 — 이 스키마의 '모든 함수'를 거부한다.
#   aws_lambda.invoke(...) / aws_s3.query_export_to_s3(...) / table_import_from_s3(...) 등은
#   문법상 정상 SELECT 라 파싱을 통과하지만, Lambda 호출·S3 입출력 등 외부작용/데이터 유출을 일으킨다.
#   함수명 마지막 요소(invoke/query_export_to_s3)만 보면 놓치므로 '스키마 전체'를 차단한다.
#   (DB 계정 권한 제한이 1차 방어, 이 검사는 Agent 측 2차 방어다.)
_SIDE_EFFECT_SCHEMAS = frozenset({
    "aws_lambda",
    "aws_s3",
    "aws_commons",
    "aws_ml", "aws_sagemaker", "aws_comprehend",  # Aurora ML 연동(외부 호출)
})

# 데이터변경 statement 노드 태그(pglast enums). CTE/본문 어디에 있어도 거부.
_DML_STMT_TAGS = frozenset({
    "InsertStmt", "UpdateStmt", "DeleteStmt", "MergeStmt",
    "CreateStmt", "DropStmt", "AlterTableStmt", "TruncateStmt",
    "GrantStmt", "CopyStmt", "DoStmt", "CallStmt", "VacuumStmt",
    "RefreshMatViewStmt", "ReindexStmt", "ClusterStmt", "LockStmt",
    "ExecuteStmt", "PrepareStmt", "VariableSetStmt", "TransactionStmt",
    "CreateFunctionStmt", "CreateTableAsStmt", "SelectIntoStmt",
    "CreateSeqStmt", "AlterSeqStmt", "IndexStmt", "ViewStmt",
    "CreateRoleStmt", "AlterRoleStmt", "DropRoleStmt",
})


def _iter_pglast_nodes(node):
    """pglast AST(ast.Node)를 재귀 순회하며 모든 하위 노드를 yield.
    [PY-C1/C2] 리스트/튜플이 중첩(리스트 안 튜플, 튜플 안 리스트 등)돼도 끝까지 내려가
    VALUES 다중 행처럼 깊이 중첩된 구조의 노드도 빠짐없이 방문한다."""
    try:
        from pglast import ast as _pgast
    except Exception:
        return

    def _walk_container(container, out):
        for item in container:
            if isinstance(item, _pgast.Node):
                out.append(item)
            elif isinstance(item, (list, tuple)):
                _walk_container(item, out)  # 중첩 컨테이너 재귀

    stack = [node]
    while stack:
        n = stack.pop()
        if not isinstance(n, _pgast.Node):
            continue
        yield n
        for attr in n:
            v = getattr(n, attr, None)
            if isinstance(v, _pgast.Node):
                stack.append(v)
            elif isinstance(v, (list, tuple)):
                collected = []
                _walk_container(v, collected)
                stack.extend(collected)


def _is_sideeffect_func(fname: str, schema: str = "") -> bool:
    """함수 호출이 부작용/위험 함수군이면 True.
    - schema 가 위험 스키마(aws_lambda/aws_s3/aws_commons/aws_ml 등)면 그 스키마의 모든 함수를 거부.
    - 그 외에는 함수명 정확 일치(_SIDE_EFFECT_FUNCS) + 접두 패턴(_SIDE_EFFECT_PREFIXES)으로 판정."""
    if schema and schema.lower() in _SIDE_EFFECT_SCHEMAS:
        return True
    if not fname:
        return False
    f = fname.lower()
    if f in _SIDE_EFFECT_FUNCS:
        return True
    for pref in _SIDE_EFFECT_PREFIXES:
        if f.startswith(pref):
            return True
    return False


def validate_single_read_query(sql_text: str) -> dict:
    """단일 읽기 전용 쿼리인지 PostgreSQL 공식 파서로 검증(주 방어, fail-closed).
    반환 dict: {safe: bool, reason: str}. EXPLAIN/EXPLAIN ANALYZE 도구가 서버 전송 전 호출."""
    if not sql_text or not sql_text.strip():
        return {"safe": False, "reason": "empty_sql"}

    try:
        from pglast import parse_sql
        from pglast import ast as pgast
    except Exception:
        # [fail-closed] 파서를 쓸 수 없으면 안전측으로 거부한다. 정규식 폴백으로 통과시키지 않는다.
        return {"safe": False, "reason": "sql_parser_unavailable_fail_closed"}

    try:
        stmts = parse_sql(sql_text)
    except Exception as e:
        return {"safe": False, "reason": "parse_error:" + type(e).__name__}

    # (1) 정확히 1개 statement
    if stmts is None or len(stmts) != 1:
        return {"safe": False, "reason": "multiple_or_zero_statements:" + str(0 if stmts is None else len(stmts))}

    raw = stmts[0]
    top = getattr(raw, "stmt", None)
    if top is None:
        return {"safe": False, "reason": "no_statement_node"}

    # (2) 최상위가 SELECT 여야 함 (WITH ... SELECT 도 SelectStmt)
    if type(top).__name__ != "SelectStmt":
        return {"safe": False, "reason": "not_a_select:" + type(top).__name__}

    # (3)+(4)+(5) 전체 AST 순회(중첩 컨테이너 포함): SELECT INTO / DML 노드 / 부작용 함수 탐지
    for n in _iter_pglast_nodes(top):
        tag = type(n).__name__
        if tag in _DML_STMT_TAGS:
            return {"safe": False, "reason": "data_modifying_node:" + tag}
        # SELECT ... INTO 는 테이블을 생성한다. SelectStmt.intoClause(IntoClause) 를 명시 거부.
        if tag == "SelectStmt":
            into = getattr(n, "intoClause", None)
            if into is not None:
                return {"safe": False, "reason": "select_into_creates_table"}
        if tag == "IntoClause":
            return {"safe": False, "reason": "select_into_creates_table"}
        if tag == "FuncCall":
            try:
                parts = [getattr(x, "sval", None) or getattr(x, "str", None) for x in (n.funcname or [])]
                parts = [p for p in parts if p]
                # funcname 은 [schema, func] 또는 [func]. 스키마 한정 호출(aws_lambda.invoke)을 놓치지 않도록
                # 스키마와 함수명을 분리해 함께 검사한다.
                fname = parts[-1] if parts else ""
                schema = parts[-2] if len(parts) >= 2 else ""
            except Exception:
                fname = ""; schema = ""
            if _is_sideeffect_func(fname, schema):
                qualified = (schema + "." + fname).lower() if schema else fname.lower()
                return {"safe": False, "reason": "sideeffect_function:" + qualified}

    return {"safe": True, "reason": "ok"}
