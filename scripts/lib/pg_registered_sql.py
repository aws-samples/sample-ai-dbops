"""Conservative SQL policy for new PostgreSQL collector registrations."""
import hashlib
import re


_ALLOWED_FUNCTIONS = frozenset({
    "abs", "avg", "bool_and", "bool_or", "ceil", "ceiling", "clock_timestamp",
    "coalesce", "count", "current_setting", "date_part", "date_trunc", "extract",
    "floor", "greatest", "least", "length", "lower", "max", "min", "nullif",
    "now", "pg_backend_pid", "pg_is_in_recovery", "round", "sum", "upper",
    "statement_timestamp",
    "age", "cardinality", "current_database", "has_function_privilege",
    "jsonb_each_text", "mxid_age", "pg_blocking_pids", "pg_current_wal_lsn",
    "pg_database_size", "pg_get_expr", "pg_last_wal_receive_lsn",
    "pg_last_xact_replay_timestamp", "pg_options_to_table", "pg_relation_size",
    "pg_total_relation_size", "pg_wal_lsn_diff", "to_jsonb", "to_regclass",
    "to_regprocedure", "unnest", "xpath",
})
_FORBIDDEN_WORDS = frozenset({
    "alter", "analyze", "backup", "begin", "call", "checkpoint", "comment", "commit",
    "copy", "create", "deallocate", "declare", "delete", "do", "drop", "execute",
    "grant", "insert", "listen", "lock", "merge", "notify", "prepare",
    "reindex", "reset", "restore", "revoke", "rollback", "savepoint", "set",
    "truncate", "unlisten", "update", "vacuum", "recursive",
})
_FORBIDDEN_OBJECTS = frozenset({
    "pg_authid", "pg_shadow", "pg_user", "pg_read_all_settings", "pg_read_all_stats",
    "pg_settings", "pg_file_settings", "pg_hba_file_rules", "pg_ident_file_mappings",
    "pg_stat_wal_receiver", "pg_subscription", "pg_user_mappings", "pg_foreign_server",
    "pg_foreign_data_wrapper", "pg_roles", "pg_user_mapping", "pg_db_role_setting",
    "information_schema", "uescape",
})
_SAFE_SETTINGS = frozenset({
    "archive_mode", "autovacuum_max_workers", "autovacuum_vacuum_scale_factor",
    "autovacuum_vacuum_threshold", "recovery_prefetch", "server_version_num",
    "track_functions",
})
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z_0-9]*|[0-9]+(?:\.[0-9]+)?|::|<=|>=|<>|!=|[(),.;*+/%=<>&|!-]")


def normalized_hash(query):
    if not isinstance(query, str):
        raise ValueError("PG 등록 SQL 본문은 문자열이어야 합니다")
    return hashlib.sha256(query.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()


def _tokens(sql):
    tokens = []
    index = 0
    while index < len(sql):
        char = sql[index]
        if char in " \t\n\r\f":
            index += 1
            continue
        if sql.startswith(("--", "/*", "*/"), index):
            raise ValueError("PG 등록 SQL: 주석(-- 또는 /* */)을 지우고 다시 등록하세요")
        if char in "$\\#@`[]{}":
            raise ValueError("PG 등록 SQL: 달러 인용·이스케이프 또는 모호한 문법은 허용하지 않습니다")
        if char == "\"":
            raise ValueError("PG 등록 SQL: 인용 식별자를 허용하지 않습니다")
        if char == "'":
            quote = char
            start = index
            index += 1
            while index < len(sql):
                if sql[index] == quote:
                    if index + 1 < len(sql) and sql[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                if sql[index] == "\\":
                    raise ValueError("PG 등록 SQL: 문자열 안의 백슬래시 이스케이프를 허용하지 않습니다")
                if ord(sql[index]) < 32 and sql[index] not in "\n\t":
                    raise ValueError("PG 등록 SQL: 문자열의 제어 문자를 거부합니다")
                index += 1
            else:
                raise ValueError("PG 등록 SQL: 닫히지 않은 인용문")
            if (tokens and tokens[-1][1] == start and tokens[-1][0].lower() in ("e", "u", "b", "x", "n")
                    or len(tokens) >= 2 and tokens[-2][0].lower() == "u" and tokens[-1][0] == "&"
                    and tokens[-1][1] == start):
                raise ValueError("PG 등록 SQL: 이스케이프/특수 문자열을 거부합니다")
            tokens.append(("string", index, start, sql[start + 1:index - 1]))
            continue
        found = _TOKEN.match(sql, index)
        if found is None:
            raise ValueError("PG 등록 SQL: 지원하지 않는 SQL 문법")
        tokens.append((found.group(), found.end(), index))
        index = found.end()
    return tokens


def validate(sql):
    if not isinstance(sql, str) or not sql.strip() or len(sql) > 20000:
        raise ValueError("PG 등록 SQL: 1~20000자 SELECT/WITH 문만 허용합니다")
    tokens = _tokens(sql)
    if tokens and tokens[-1][0] == ";":
        tokens.pop()
    if not tokens or tokens[0][0].lower() not in ("select", "with"):
        raise ValueError("PG 등록 SQL: 단일 SELECT/WITH 문만 허용합니다")
    if any(value == ";" for value, *_ in tokens):
        raise ValueError("PG 등록 SQL: 여러 구문을 허용하지 않습니다")
    _validate_tokens(tokens, select_required=True)
    return sql


def _validate_tokens(tokens, select_required=False, depth=0, parent_function=None):
    if select_required and (len(tokens) < 2 or tokens[0][0].lower() not in ("select", "with")):
        raise ValueError("PG 등록 SQL: 완결된 SELECT/WITH 서브쿼리가 필요합니다")
    if not tokens or tokens[-1][0].lower() in ("(", ",", ".", "as", "select", "from", "where", "and", "or", "not"):
        raise ValueError("PG 등록 SQL: SQL 문장 또는 괄호가 완결되지 않았습니다")
    position = 0
    while position < len(tokens):
        value = tokens[position][0]
        word = value.lower()
        if value == ")":
            raise ValueError("PG 등록 SQL: 괄호가 불균형합니다")
        if word in _FORBIDDEN_WORDS or word in _FORBIDDEN_OBJECTS or re.fullmatch(r"lo_[a-z0-9_]+", word) or word.startswith(("dblink", "pg_advisory_", "pg_logical_emit_", "pg_read_", "pg_file_", "pg_ls_", "pg_stat_reset")) or word in ("nextval", "setval", "currval", "lastval", "txid_current", "pg_current_xact_id", "pg_current_xact_id_if_assigned", "pg_notify", "pg_sleep", "pg_terminate_backend", "pg_cancel_backend", "set_config", "query_to_xml"):
            raise ValueError("PG 등록 SQL: 변경·관리·자격정보 접근을 허용하지 않습니다(%s)" % word)
        if word == "into" or word == "for" and position + 1 < len(tokens) and tokens[position + 1][0].lower() in ("update", "share", "key"):
            raise ValueError("PG 등록 SQL: SELECT INTO/잠금을 허용하지 않습니다")
        if position + 1 < len(tokens) and tokens[position + 1][0] == "(":
            if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", value) and word not in _ALLOWED_FUNCTIONS and word not in ("as", "in", "values", "over", "partition", "filter", "with", "and", "or", "not", "exists", "from"):
                raise ValueError("PG 등록 SQL: 허용되지 않은 함수/식별자(%s)" % word)
        if value == "::" and (position + 1 == len(tokens) or tokens[position + 1][0].lower() not in ("int", "integer", "bigint", "numeric", "text", "float8", "date", "timestamp", "timestamptz", "boolean")):
            raise ValueError("PG 등록 SQL: 사용자 정의 형변환을 허용하지 않습니다")
        if value == "." and position + 2 < len(tokens) and tokens[position + 2][0] == "(":
            raise ValueError("PG 등록 SQL: 스키마 지정 함수를 허용하지 않습니다")
        if value == "(":
            if depth >= 16:
                raise ValueError("PG 등록 SQL: 괄호 중첩은 16단계 이하여야 합니다")
            closing = position + 1
            level = 1
            while closing < len(tokens) and level:
                if tokens[closing][0] == "(":
                    level += 1
                elif tokens[closing][0] == ")":
                    level -= 1
                closing += 1
            if level:
                raise ValueError("PG 등록 SQL: 괄호가 불균형합니다")
            inner = tokens[position + 1:closing - 1]
            owner = tokens[position - 1][0].lower() if position else ""
            is_subquery = owner == "exists" or owner == "from" and parent_function != "extract"
            if is_subquery and (not inner or inner[0][0].lower() != "select"):
                raise ValueError("PG 등록 SQL: FROM/EXISTS 괄호에는 SELECT 서브쿼리만 허용합니다")
            if owner == "current_setting":
                _check_setting(inner)
            if inner:
                _validate_tokens(inner, select_required=is_subquery, depth=depth + 1, parent_function=owner)
            elif owner not in _ALLOWED_FUNCTIONS:
                raise ValueError("PG 등록 SQL: 빈 괄호는 허용된 함수에만 사용할 수 있습니다")
            position = closing
            continue
        position += 1


def _check_setting(tokens):
    if (not tokens or tokens[0][0] != "string"
            or len(tokens) not in (1, 3)
            or len(tokens) == 3 and (tokens[1][0] != "," or tokens[2][0].lower() not in ("true", "false"))):
        raise ValueError("PG 등록 SQL: current_setting은 승인된 설정 이름 리터럴만 허용합니다")
    value, end, start, literal = tokens[0]
    if value != "string" or end - start < 2:
        raise ValueError("PG 등록 SQL: current_setting 설정 이름이 올바르지 않습니다")
    if literal not in _SAFE_SETTINGS:
        raise ValueError("PG 등록 SQL: current_setting의 미승인 설정 이름을 거부합니다")
