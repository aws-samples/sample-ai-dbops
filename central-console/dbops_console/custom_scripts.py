"""dbops_console.custom_scripts — 커스텀 수집 쿼리(원본 tier 파일)의 읽기/검증/변경안 생성.

편집 대상은 "운영자가 관리하는 원본 tier 파일" 뿐이다.
  - custom-metrics/<engine>/{realtime,standard,deep}.yaml
  - custom-metrics/oracle/official/{realtime,standard,deep}.yaml (공식 exporter 형식 원본)
생성물/비지원 파일은 목록에는 보이되 editable=false + 이유를 함께 준다.
  - custom-metrics/mysql/sql-exporter/*.yaml : convert-mysql-collectors.py 가 생성(수정 시 덮어써짐)
  - custom-metrics/redis/redis-custom-metrics.lua : Lua 는 안전 문법 검증 수단이 없어 편집 비활성

검증 정책(fail-closed, 원래 정책을 느슨하게 만들지 않는다):
  1) 경로: 카탈로그에 있는 editable 파일만. 상위 경로 탈출/심볼릭 링크/레포 외부 거부.
  2) 크기/문자: 256KiB 이하, NUL·CR 금지.
  3) YAML: SafeLoader 전용(임의 태그 금지) + 엔진별 실제 exporter 스키마 키 화이트리스트.
  4) 식별자 고정: collector_name / tier 등 '배포 배선이 참조하는 이름'은 바꿀 수 없다.
  5) SQL: 주석/문자열을 마스킹한 뒤 구문 단위로 선두 토큰이 SELECT/WITH/SHOW/EXPLAIN 인
     읽기 전용만 허용(세미콜론으로 이어붙인 모든 구문 각각 검사). DML/DDL·프로시저·실행·
     파일/네트워크/자격증명·설정변경·유지보수 구문은 임베디드 형태까지 거부.
     PostgreSQL 은 pglast 가 있으면 파서 수준에서 SelectStmt 외를 추가 거부(없으면 경고).
"""
from __future__ import annotations

import re

from .collection import (
    ConfigError,
    file_change,
    read_text,
    safe_repo_path,
    safe_yaml,
    safe_yaml_all,
    sha256_text,
)

TIERS = ("realtime", "standard", "deep")
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "redis")

FORMAT_BY_DIR = {
    "mysql": "mysqld_exporter",
    "postgresql": "postgres_exporter",
    "sqlserver": "sql_exporter",
    "oracle": "oracle_exporter",
    "oracle/official": "oracle_exporter",
    "redis": "redis_tier",
}

MAX_SCRIPT_BYTES = 256 * 1024
MAX_BLOCKS = 400
MAX_SQL_CHARS = 20000
MAX_IDENT = 128

_GENERATED = [
    (
        "custom-metrics/mysql/sql-exporter/%s.yaml" % tier,
        "mysql",
        tier,
        "sql_exporter",
        "scripts/convert-mysql-collectors.py 가 custom-metrics/mysql/%s.yaml 에서 생성합니다 — "
        "원본(mysql/%s.yaml)을 편집하세요." % (tier, tier),
    )
    for tier in TIERS
]
_UNSUPPORTED = [
    (
        "custom-metrics/redis/redis-custom-metrics.lua",
        "redis",
        None,
        "lua",
        "Lua 스크립트는 콘솔이 안전성을 검증할 수 있는 문법 경계가 없어 편집을 비활성화했습니다 "
        "(읽기 전용 보장·금지 명령 판정 불가). 변경은 리포지토리 리뷰 경로로만 진행하세요.",
    )
]

_METRIC_NAME = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:]{0,127}$")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_DURATION = re.compile(r"^[0-9]{1,6}s$")
_LABEL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_REDIS_ENTRY_MAX = 300

# 임베디드(SELECT 안/CTE 안)에서도 거부해야 하는 구문·함수.
_DENY = [
    (r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|DROP|ALTER|CREATE|RENAME|GRANT|REVOKE|UPSERT)\b", "데이터/스키마 변경 구문"),
    (r"\bREPLACE\s+INTO\b", "데이터 변경 구문"),
    (r"\bCOMMENT\s+ON\b", "스키마 변경 구문"),
    (r"\bLOCK\s+TABLES?\b", "테이블 잠금 구문"),
    (r"\bSET\s+(GLOBAL|SESSION|PERSIST|PERSIST_ONLY)\b", "서버/세션 설정 변경 구문"),
    (r"\bSET\s+@@", "서버 변수 변경 구문"),
    (r"\bALTER\s+SYSTEM\b", "서버 설정 변경 구문"),
    (r"\b(sp_configure|RECONFIGURE|DBCC|SHUTDOWN)\b", "서버 설정/관리 구문"),
    (r"\b(FLUSH|RESET)\s+[A-Za-z]", "서버 상태 초기화 구문"),
    (r"\bCONFIG\s+SET\b", "서버 설정 변경 구문"),
    (r"\b(EXEC|EXECUTE|CALL|PREPARE|DEALLOCATE|DECLARE|LISTEN|UNLISTEN|NOTIFY)\b", "실행/프로시저 구문"),
    (r"\b(BEGIN|COMMIT|ROLLBACK|SAVEPOINT)\b", "트랜잭션 제어 구문"),
    (r"\b(PROCEDURE|FUNCTION|TRIGGER)\b", "프로시저/함수 정의 구문"),
    (r"\b(xp_cmdshell|sp_OACreate|sp_OAMethod|sp_executesql|sp_addextendedproc)\b", "확장 프로시저"),
    (r"\b(OPENROWSET|OPENDATASOURCE|OPENQUERY|OPENXML|BULK\s+INSERT)\b", "외부 데이터 소스 접근"),
    (r"\b(LOAD\s+DATA|LOAD_FILE|INTO\s+OUTFILE|INTO\s+DUMPFILE)\b", "파일 입출력"),
    (r"\bCOPY\s+", "파일/프로그램 입출력"),
    (r"\b(pg_read_file|pg_read_binary_file|pg_ls_dir|pg_stat_file|lo_import|lo_export|lo_get)\b", "파일 접근 함수"),
    (r"\b(dblink|dblink_connect|postgres_fdw|dblink_exec)\b", "외부 네트워크 접근"),
    (r"\b(UTL_FILE|UTL_HTTP|UTL_TCP|UTL_SMTP|UTL_INADDR|DBMS_PIPE|DBMS_SCHEDULER|DBMS_JOB|DBMS_CRYPTO|DBMS_LOB|BFILENAME|HTTPURITYPE)\b", "파일/네트워크 패키지"),
    (r"\b(pg_authid|pg_shadow|sys\.sql_logins|sys\.syslogins)\b", "자격증명 테이블 조회"),
    (r"\bmysql\s*\.\s*user\b", "자격증명 테이블 조회"),
    (r"\b(IDENTIFIED\s+BY|PASSWORD\s*\()", "자격증명 구문"),
    (r"\b(pg_terminate_backend|pg_cancel_backend|KILL)\b", "세션 종료 구문"),
    (r"\b(VACUUM|ANALYZE|REINDEX|CHECKPOINT|BACKUP|RESTORE)\b", "유지보수 구문"),
    (r"\b(OPTIMIZE|REPAIR)\s+TABLE\b", "유지보수 구문"),
    (r"\b(pg_reload_conf|pg_rotate_logfile|pg_switch_wal|pg_switch_xlog|pg_promote|pg_create_restore_point)\b", "서버 제어 함수"),
    (r"\b(pg_drop_replication_slot|pg_create_physical_replication_slot|pg_create_logical_replication_slot|pg_replication_slot_advance)\b", "복제 슬롯 변경 함수"),
    (r"\bpg_stat_reset[a-z_]*\b", "통계 초기화 함수"),
    (r"\b(set_config|pg_log_backend_memory_contexts|pg_file_write|pg_file_unlink|pg_logdir_ls|pg_import_system_collations)\b", "설정/파일 변경 함수"),
    (r"\b(sys_exec|sys_eval|execute_prepared_stmt|ps_setup_[a-z_]+|diagnostics)\b", "실행/설정 변경 프로시저"),
    (r"\b(xp_[A-Za-z0-9_]+|sp_[A-Za-z0-9_]+|fn_xe_file_target_read_file|dm_os_file_exists)\b", "확장 프로시저/파일 접근"),
    (r"\b(DBMS_[A-Za-z0-9_]+|UTL_[A-Za-z0-9_]+)\b", "Oracle 내장 패키지"),
    (r"\b(pg_sleep|pg_sleep_for|pg_sleep_until|SLEEP|BENCHMARK|GET_LOCK|RELEASE_LOCK)\s*\(", "지연/잠금 함수"),
    (r"\bWAITFOR\s+(DELAY|TIME)\b", "지연 구문"),
    (r"\bINTO\s+(#|@|\[)", "임시 테이블/변수 생성 구문"),
    (r"\bSELECT\s+.*\bINTO\s+[A-Za-z_#@\[]", "SELECT INTO 구문"),
]
_DENY_RE = [(re.compile(pattern, re.IGNORECASE | re.DOTALL), label) for pattern, label in _DENY]
_LEADING_ALLOWED = ("SELECT", "WITH", "SHOW", "EXPLAIN")
_PLAIN_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,127}$")


# ─────────────────────────────────────────────────────────────────────────────
# 카탈로그
# ─────────────────────────────────────────────────────────────────────────────
def _editable_paths():
    items = []
    for engine in ENGINES:
        for tier in TIERS:
            items.append(("custom-metrics/%s/%s.yaml" % (engine, tier), engine, tier, FORMAT_BY_DIR[engine]))
    for tier in TIERS:
        items.append(("custom-metrics/oracle/official/%s.yaml" % tier, "oracle", tier, "oracle_exporter"))
    return items


def _row(repo, relative, engine, tier, fmt, editable, note):
    path = safe_repo_path(repo, relative)
    if not path.is_file():
        return None
    content = read_text(path, limit=MAX_SCRIPT_BYTES * 4)
    return {
        "path": relative,
        "engine": engine,
        "tier": tier,
        "format": fmt,
        "content": content,
        "sha256": sha256_text(content),
        "bytes": len(content.encode("utf-8")),
        "max_bytes": MAX_SCRIPT_BYTES,
        "editable": editable,
        "validation_note": note,
    }


def catalog(repo) -> list:
    """편집 가능한 원본 tier 파일 + 비편집 파일(이유 포함)."""
    rows = []
    for relative, engine, tier, fmt in _editable_paths():
        note = {
            "mysqld_exporter": "mysqld_exporter 커스텀 쿼리 형식(여러 YAML 문서). 읽기 전용 SELECT/SHOW/EXPLAIN 만 허용.",
            "postgres_exporter": "postgres_exporter --extend.query-path 형식. 읽기 전용 쿼리만 허용(cache_seconds 는 배포 시 주기로 주입).",
            "sql_exporter": "sql_exporter collector 형식. collector_name 변경 불가(배포 배선이 참조), min_interval 은 배포 시 주기로 주입.",
            "oracle_exporter": "oracledb exporter custom metrics 형식. request 는 읽기 전용 쿼리만 허용.",
            "redis_tier": "redis tier 수집 범위 선언(SQL 없음). tier 값 변경 불가, 지표명 목록만 편집.",
        }[fmt]
        row = _row(repo, relative, engine, tier, fmt, True, note)
        if row:
            rows.append(row)
    for relative, engine, tier, fmt, reason in _GENERATED + _UNSUPPORTED:
        row = _row(repo, relative, engine, tier, fmt, False, reason)
        if row:
            rows.append(row)
    return rows


def _entry(repo, relative):
    for item in catalog(repo):
        if item["path"] == relative:
            return item
    raise ConfigError("this file is not managed by the console: %s" % relative)


def read_script(repo, path) -> dict:
    if not isinstance(path, str):
        raise ConfigError("script path must be a string")
    safe_repo_path(repo, path)
    return _entry(repo, path)


# ─────────────────────────────────────────────────────────────────────────────
# SQL 읽기전용 검증
# ─────────────────────────────────────────────────────────────────────────────
def _quoted_replacement(inner: str, quote: str) -> str:
    """인용 토큰의 '내용' 을 그대로 지우지 않는다.

    SELECT pg_catalog."pg_terminate_backend"(1) 처럼 인용 식별자로 함수명을 감싸면
    내용을 공백으로 지우는 마스킹은 금지 함수 판정을 그대로 통과시킨다(실제 우회).
    평범한 식별자 모양이면 인용만 벗겨 남기고, 그 외(공백/기호가 섞인 자연어 리터럴)는
    구조만 남긴다.
    """
    if quote == "'":
        # 문자열 리터럴은 항상 지운다. 리터럴 자체는 실행되지 않으며(동적 SQL 구문은 별도로
        # 금지), 내용을 남기면 has_function_privilege(...,'EXECUTE') 같은 읽기 전용 조회가
        # 오탐으로 막힌다.
        return " ' ' "
    if _PLAIN_IDENT.match(inner or ""):
        return " %s " % inner
    return " ident "


def mask_sql(sql: str) -> str:
    """주석을 제거하고 문자열/인용 식별자 내용을 공백으로 마스킹한다(구조는 유지)."""
    out = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        two = sql[i:i + 2]
        if two == "--":
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if two == "/*":
            depth, i = 1, i + 2
            while i < n and depth:
                if sql[i:i + 2] == "/*":
                    depth, i = depth + 1, i + 2
                elif sql[i:i + 2] == "*/":
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            out.append(" ")
            continue
        if ch == "$":
            m = re.match(r"\$[A-Za-z_0-9]*\$", sql[i:])
            if m:
                tag = m.group(0)
                end = sql.find(tag, i + len(tag))
                i = n if end < 0 else end + len(tag)
                out.append(" ' ' ")
                continue
        if ch in "'\"`":
            quote = ch
            i += 1
            start = i
            while i < n:
                if sql[i] == "\\" and quote == "'":
                    i += 2
                    continue
                if sql[i] == quote:
                    if sql[i:i + 2] == quote * 2:
                        i += 2
                        continue
                    break
                i += 1
            inner = sql[start:i]
            i = min(i + 1, n)
            out.append(_quoted_replacement(inner, quote))
            continue
        if ch == "[":
            end = sql.find("]", i)
            inner = sql[i + 1:end] if end >= 0 else ""
            i = n if end < 0 else end + 1
            out.append(_quoted_replacement(inner, "["))
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def split_statements(masked: str) -> list:
    return [s for s in (part.strip() for part in masked.split(";")) if s]


def _leading_token(statement: str) -> str:
    text = statement.lstrip("( \t\n\r")
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text)
    return (m.group(0) if m else "").upper()


def _pg_parser_check(sql: str, warnings: list) -> None:
    """pglast 가 있으면 파서 수준에서 읽기 전용 구문만 통과시킨다(선택 의존성)."""
    try:
        import pglast
    except Exception:
        if "pglast 미설치 — PostgreSQL 파서 검증 없이 정규식 경계만 적용했습니다." not in warnings:
            warnings.append("pglast 미설치 — PostgreSQL 파서 검증 없이 정규식 경계만 적용했습니다.")
        return
    try:
        parsed = pglast.parse_sql(sql)
    except Exception as exc:
        raise ConfigError("PostgreSQL 파서가 거부한 구문입니다: %s" % str(exc).replace("\n", " ")[:160])
    for raw in parsed:
        node = getattr(raw, "stmt", None)
        kind = type(node).__name__
        if kind not in {"SelectStmt", "ExplainStmt", "VariableShowStmt"}:
            raise ConfigError("PostgreSQL 읽기 전용 구문이 아닙니다(%s)" % kind)


_DOLLAR_QUOTED = re.compile(r"\$([A-Za-z_][A-Za-z_0-9]*)?\$(.*?)\$\1\$", re.S)


def _check_dollar_quoted(sql, engine, label, warnings, depth=0):
    """달러 인용 본문을 읽기 전용 SQL 로 검사하고, 본문 자리를 일반 문자열로 바꾼 SQL 을 돌려준다."""
    def replace(match):
        body = match.group(2)
        if depth >= 2:
            raise ConfigError("%s: 달러 인용이 너무 깊게 중첩되어 있습니다" % label)
        validate_sql(body, engine, "%s (달러 인용 본문)" % label, warnings, _depth=depth + 1)
        return "'dollar_quoted_text'"
    return _DOLLAR_QUOTED.sub(replace, sql)


def validate_sql(sql, engine, label, warnings, _depth=0) -> int:
    """읽기 전용 SQL 만 허용. 통과한 구문 수를 돌려준다."""
    if not isinstance(sql, str) or not sql.strip():
        raise ConfigError("%s: query text is required" % label)
    if len(sql) > MAX_SQL_CHARS:
        raise ConfigError("%s: query is longer than %d characters" % (label, MAX_SQL_CHARS))
    if "\x00" in sql:
        raise ConfigError("%s: query contains a NUL byte" % label)
    if "/*!" in sql:
        raise ConfigError("%s: MySQL 실행 주석(/*! ... */)은 허용하지 않습니다" % label)
    if engine == "postgresql":
        # PostgreSQL 은 달러 인용($tag$ ... $tag$)으로 문자열을 쓴다. 릴리스의 수집 쿼리도 query_to_xml 에
        # 넘기는 조회문을 이렇게 쓰므로(pg_std_top_sql_by_time) 통째로 금지하면 그 파일을 건드리는 변경이 모두 막힌다.
        # 대신 인용된 본문을 같은 규칙으로 다시 검사하고(읽기 전용 조회문이어야 한다), 바깥 구문에서는
        # 그 자리를 일반 문자열로 바꿔 계속 검사한다. DO $$ ... $$ 같은 블록은 바깥 구문 검사에서 거부된다.
        sql = _check_dollar_quoted(sql, engine, label, warnings, _depth)
    if re.search(r"\$[A-Za-z_0-9]*\$", sql):
        raise ConfigError("%s: 달러 인용($$ ... $$) 블록은 허용하지 않습니다" % label)
    masked = mask_sql(sql)
    statements = split_statements(masked)
    if not statements:
        raise ConfigError("%s: no SQL statement found" % label)
    for statement in statements:
        token = _leading_token(statement)
        if token not in _LEADING_ALLOWED:
            raise ConfigError(
                "%s: 읽기 전용 구문만 허용합니다(%s 로 시작하는 구문 거부; SELECT/WITH/SHOW/EXPLAIN 만 가능)"
                % (label, token or "알 수 없는 토큰")
            )
        for pattern, reason in _DENY_RE:
            hit = pattern.search(statement)
            if hit:
                raise ConfigError(
                    "%s: %s 이(가) 포함되어 거부했습니다(%s)"
                    % (label, reason, hit.group(0).strip()[:40])
                )
    if engine == "postgresql":
        _pg_parser_check(sql, warnings)
    return len(statements)


# ─────────────────────────────────────────────────────────────────────────────
# 엔진별 스키마 검증
# ─────────────────────────────────────────────────────────────────────────────
def _check_keys(obj, allowed, label):
    if not isinstance(obj, dict):
        raise ConfigError("%s must be a mapping" % label)
    unknown = set(obj) - set(allowed)
    if unknown:
        raise ConfigError("%s: unsupported keys %s" % (label, ", ".join(sorted(map(str, unknown)))))


def _check_metric_list(raw, label):
    """mysqld/postgres exporter 의 metrics: [{column: {usage, description, ...}}]"""
    if not isinstance(raw, list) or not raw:
        raise ConfigError("%s.metrics must be a non-empty list" % label)
    for item in raw:
        if not isinstance(item, dict) or len(item) != 1:
            raise ConfigError("%s.metrics entries must map one column" % label)
        for column, spec in item.items():
            if not isinstance(column, str) or not _IDENT.match(column):
                raise ConfigError("%s.metrics: invalid column name" % label)
            _check_keys(spec, {"usage", "description", "metric_name"}, "%s.metrics.%s" % (label, column))
            usage = spec.get("usage")
            if usage is not None and usage not in {"GAUGE", "COUNTER", "LABEL", "DISCARD", "HISTOGRAM"}:
                raise ConfigError("%s.metrics.%s.usage is not supported" % (label, column))


def _validate_query_map(docs, engine, fmt, warnings):
    allowed_block = {"query", "metrics"} | ({"master", "cache_seconds"} if fmt == "postgres_exporter" else set())
    count = 0
    for doc in docs:
        if not isinstance(doc, dict) or not doc:
            raise ConfigError("each document must be a non-empty mapping of metric blocks")
        for name, block in doc.items():
            if not isinstance(name, str) or not _METRIC_NAME.match(name):
                raise ConfigError("invalid metric block name: %r" % (name,))
            _check_keys(block, allowed_block, name)
            if "query" not in block:
                raise ConfigError("%s: query is required" % name)
            if fmt == "postgres_exporter":
                if "master" in block and not isinstance(block["master"], bool):
                    raise ConfigError("%s.master must be a boolean" % name)
                if "cache_seconds" in block and (
                    isinstance(block["cache_seconds"], bool) or not isinstance(block["cache_seconds"], int)
                    or not 0 <= block["cache_seconds"] <= 86400
                ):
                    raise ConfigError("%s.cache_seconds must be an integer 0-86400" % name)
            _check_metric_list(block.get("metrics"), name)
            count += validate_sql(block["query"], engine, name, warnings)
            if count > MAX_BLOCKS:
                raise ConfigError("too many queries in one file (max %d)" % MAX_BLOCKS)
    return count


def _validate_sql_exporter(doc, engine, original, warnings):
    _check_keys(doc, {"collector_name", "min_interval", "queries", "metrics"}, "collector")
    name = doc.get("collector_name")
    if not isinstance(name, str) or not _IDENT.match(name):
        raise ConfigError("collector_name must be a simple identifier")
    if original is not None and name != original.get("collector_name"):
        raise ConfigError(
            "collector_name 은 변경할 수 없습니다(배포가 %s 를 참조합니다)" % original.get("collector_name")
        )
    if "min_interval" in doc and not (isinstance(doc["min_interval"], str) and _DURATION.match(doc["min_interval"])):
        raise ConfigError("min_interval must look like '10s' (배포 시 tier 주기로 주입됩니다)")
    queries = doc.get("queries") or []
    if not isinstance(queries, list) or not queries:
        raise ConfigError("queries must be a non-empty list")
    names, count = set(), 0
    for item in queries:
        _check_keys(item, {"query_name", "query"}, "queries entry")
        qname = item.get("query_name")
        if not isinstance(qname, str) or not _IDENT.match(qname) or qname in names:
            raise ConfigError("query_name must be a unique simple identifier")
        names.add(qname)
        count += validate_sql(item.get("query"), engine, qname, warnings)
    metrics = doc.get("metrics") or []
    if not isinstance(metrics, list) or not metrics:
        raise ConfigError("metrics must be a non-empty list")
    for metric in metrics:
        _check_keys(
            metric,
            {"metric_name", "type", "help", "key_labels", "value_label", "values", "query_ref", "query",
             "static_labels", "timestamp_value"},
            "metrics entry",
        )
        if not isinstance(metric.get("metric_name"), str) or not _METRIC_NAME.match(metric["metric_name"]):
            raise ConfigError("metrics entry: invalid metric_name")
        if metric.get("type") not in {"gauge", "counter", None}:
            raise ConfigError("metrics entry: type must be gauge or counter")
        for key in ("key_labels", "values"):
            value = metric.get(key)
            if value is None:
                continue
            if not isinstance(value, list) or not all(isinstance(x, str) and _LABEL.match(x) for x in value):
                raise ConfigError("metrics entry: %s must be a list of identifiers" % key)
        if metric.get("query_ref") is not None and metric["query_ref"] not in names:
            raise ConfigError("metrics entry: query_ref must point to a declared query")
        if metric.get("query") is not None:
            count += validate_sql(metric["query"], engine, metric["metric_name"], warnings)
        if metric.get("query_ref") is None and metric.get("query") is None:
            raise ConfigError("metrics entry: query or query_ref is required")
    if count > MAX_BLOCKS:
        raise ConfigError("too many queries in one file (max %d)" % MAX_BLOCKS)
    return count


def _validate_oracle(doc, engine, warnings):
    _check_keys(doc, {"metrics"}, "oracle document")
    metrics = doc.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        raise ConfigError("metrics must be a non-empty list")
    count, contexts = 0, set()
    for metric in metrics:
        _check_keys(
            metric,
            {"context", "request", "metricsdesc", "metricstype", "labels", "scrapeinterval", "querytimeout",
             "ignorezeroresult", "fieldtoappend"},
            "metrics entry",
        )
        context = metric.get("context")
        if not isinstance(context, str) or not _IDENT.match(context) or context in contexts:
            raise ConfigError("metrics entry: context must be a unique simple identifier")
        contexts.add(context)
        desc = metric.get("metricsdesc")
        if not isinstance(desc, dict) or not desc:
            raise ConfigError("%s: metricsdesc is required" % context)
        for column, text in desc.items():
            if not isinstance(column, str) or not _IDENT.match(column) or not isinstance(text, str):
                raise ConfigError("%s: metricsdesc must map column -> description" % context)
        types = metric.get("metricstype") or {}
        if not isinstance(types, dict) or any(v not in {"gauge", "counter"} for v in types.values()):
            raise ConfigError("%s: metricstype must map column -> gauge|counter" % context)
        labels = metric.get("labels") or []
        if not isinstance(labels, list) or not all(isinstance(x, str) and _LABEL.match(x) for x in labels):
            raise ConfigError("%s: labels must be identifiers" % context)
        for key in ("scrapeinterval", "querytimeout"):
            if key in metric and not (isinstance(metric[key], str) and _DURATION.match(metric[key])):
                raise ConfigError("%s: %s must look like '10s'" % (context, key))
        if "ignorezeroresult" in metric and not isinstance(metric["ignorezeroresult"], bool):
            raise ConfigError("%s: ignorezeroresult must be a boolean" % context)
        count += validate_sql(metric.get("request"), engine, context, warnings)
    if count > MAX_BLOCKS:
        raise ConfigError("too many queries in one file (max %d)" % MAX_BLOCKS)
    return count


def _validate_redis_tier(doc, tier, original):
    _check_keys(doc, {"tier", "description", "metrics"}, "redis tier document")
    if doc.get("tier") != tier:
        raise ConfigError("tier 값은 %r 로 고정입니다(파일/배포 배선과 일치해야 합니다)" % tier)
    if original is not None and doc.get("tier") != original.get("tier"):
        raise ConfigError("tier 값은 변경할 수 없습니다")
    if "description" in doc and not isinstance(doc["description"], str):
        raise ConfigError("description must be a string")
    metrics = doc.get("metrics")
    if not isinstance(metrics, list) or not metrics or len(metrics) > MAX_BLOCKS:
        raise ConfigError("metrics must be a non-empty list (max %d entries)" % MAX_BLOCKS)
    for item in metrics:
        if not isinstance(item, str) or not item.strip() or len(item) > _REDIS_ENTRY_MAX:
            raise ConfigError("metrics entries must be short strings (max %d characters)" % _REDIS_ENTRY_MAX)
        if any(ord(c) < 32 for c in item):
            raise ConfigError("metrics entries must not contain control characters")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# 공개 API
# ─────────────────────────────────────────────────────────────────────────────
def validate_content(repo, relative, content) -> dict:
    entry = _entry(repo, relative)
    if not entry["editable"]:
        raise ConfigError("이 파일은 콘솔에서 편집할 수 없습니다: %s" % entry["validation_note"])
    if not isinstance(content, str) or not content.strip():
        raise ConfigError("script content must be a non-empty string")
    raw = content.encode("utf-8")
    if len(raw) > MAX_SCRIPT_BYTES:
        raise ConfigError("script is larger than %d bytes" % MAX_SCRIPT_BYTES)
    if "\x00" in content or "\r" in content:
        raise ConfigError("script must not contain NUL or CR characters (LF only)")

    fmt, engine, tier = entry["format"], entry["engine"], entry["tier"]
    warnings = []
    if fmt == "mysqld_exporter":
        docs = safe_yaml_all(content, relative)
        queries = _validate_query_map(docs, engine, fmt, warnings)
    elif fmt == "postgres_exporter":
        doc = safe_yaml(content, relative)
        queries = _validate_query_map([doc], engine, fmt, warnings)
    elif fmt == "sql_exporter":
        doc = safe_yaml(content, relative)
        original = safe_yaml(entry["content"], relative)
        queries = _validate_sql_exporter(doc, engine, original, warnings)
    elif fmt == "oracle_exporter":
        doc = safe_yaml(content, relative)
        queries = _validate_oracle(doc, engine, warnings)
    else:
        doc = safe_yaml(content, relative)
        original = safe_yaml(entry["content"], relative)
        queries = _validate_redis_tier(doc, tier, original)
    return {
        "path": relative,
        "engine": engine,
        "tier": tier,
        "format": fmt,
        "queries": queries,
        "warnings": warnings,
        "notes": [
            "저장은 로컬 파일 변경안일 뿐이며 배포가 아닙니다 — 반영은 중앙 동기화(central-sync publish) 단계가 필요합니다.",
        ],
    }


def validate(repo, payload) -> dict:
    if not isinstance(payload, dict):
        raise ConfigError("scripts payload must be an object")
    unknown = set(payload) - {"path", "content"}
    if unknown:
        raise ConfigError("unknown script fields: %s" % ", ".join(sorted(unknown)))
    path, content = payload.get("path"), payload.get("content")
    if not isinstance(path, str):
        raise ConfigError("script path must be a string")
    safe_repo_path(repo, path)
    return validate_content(repo, path, content)


def build_changes(repo, payload) -> list:
    result = validate(repo, payload)
    change = file_change(repo, result["path"], payload["content"])
    return [change] if change else []
