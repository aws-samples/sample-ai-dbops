"""
AI DBOps 에이전트 DB 계정 부트스트랩 (CloudFormation Custom Resource, FR-BOOT).

마스터 계정으로 Workshop DB 에 접속해 에이전트 전용 계정을 만들고, 비밀번호를
Secrets Manager 시크릿 값(CFN 이 생성)과 맞춥니다. 몇 번을 다시 실행해도 결과가 같습니다.

  Aurora PostgreSQL : dbagent_readonly (pg_monitor, pg_read_all_data, 세션 read-only)
                      dbagent_action   (pg_monitor, pg_maintain, pg_signal_backend, pg_read_all_data = 모든 스키마 USAGE)
  Aurora MySQL      : dbagent_readonly (PROCESS, REPLICATION CLIENT, 성능/sys 스키마 조회, 사용자 스키마 조회)
                      dbagent_action   (PROCESS, 사용자 스키마 SELECT/INSERT/ALTER/INDEX, CONNECTION_ADMIN)
  조치 계정의 범위는 그 DB 의 모든 사용자 스키마다 (2026-12-04 까지는 이름이 workshop_ 로 시작하는 스키마뿐이었다).
  MySQL 은 시스템 스키마(mysql · sys · performance_schema · information_schema)에 테이블 권한을 주지 않으려고 전역(*.*)이
  아니라 이 코드가 실행될 때 있는 스키마마다 권한을 준다: 나중에 만든 스키마는 부트스트랩을 다시 실행해야 들어간다.
  RDS SQL Server    : dbagent_readonly (VIEW SERVER STATE, VIEW ANY DEFINITION)

추가 대상 (EXTRA_TARGETS)
  엔진마다 하나인 위 계정 말고, 같은 엔진의 다른 DB 에도 계정을 만들 수 있습니다. 그 DB 의 계정 시크릿
  (<환경 이름>/db/<DB 식별자>/readonly · action)은 CloudFormation 이 아니라 이 Lambda 가 만들고 지웁니다.
  계정 이름과 권한은 위와 같고, 비밀번호는 DB 마다 다릅니다.
  목록에서 뺀 DB 의 계정 시크릿은 지우지 않습니다 (그 DB 에 계정이 남아 있고, 다시 더하면 같은 계정을 그대로 씁니다).
  스택을 지울 때 지금의 추가 대상과 전에 추가 대상이었던 DB (Custom Resource 의 ExtraRetiredTargets) 의 시크릿을 지웁니다.

호출 형태
  - CloudFormation Custom Resource (Create/Update 실행, Delete 는 계정을 남겨 둠. 추가 대상의 시크릿은 지움)
  - 직접 호출: {"action": "run"} → 결과 dict 반환 (CFN 없이 재실행/점검용)

ElastiCache Valkey 는 AUTH/RBAC 이 꺼져 있어(user group 없음) 계정을 만들지 않습니다.
에이전트 Valkey 도구는 CloudWatch/ElastiCache API 만 사용합니다.
"""

import json
import logging
import os
import re
import secrets as _random
import socket
import string
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_sm = boto3.client("secretsmanager")

# CFN GenerateSecretString(ExcludePunctuation) 결과와 같은 형식만 허용
_PW_RE = re.compile(r"^[A-Za-z0-9]{24,128}$")
_USER_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_PHYSICAL_ID = "dbops-agent-db-accounts"
# 만들기(Create)가 실패했을 때 돌려주는 ID. CloudFormation 은 실패한 리소스를 지우라고 Delete 를 보내는데, 그때 추가 대상의
# 계정 시크릿을 지우면 안 된다: 일부 DB 에는 이미 계정이 만들어졌고, 다시 실행할 때 그 시크릿의 비밀번호로 접속해
# "이 스택의 계정" 임을 확인한다 (시크릿을 지우면 다시 실행이 "다른 설치의 계정" 이라며 실패한다).
_NOT_CREATED_ID = "dbops-agent-db-accounts-not-created"
# 추가 대상 (같은 엔진의 다른 DB): 식별자 · 주소 형식과 개수 상한. 시크릿 이름은 <환경 이름>/db/<식별자>/<역할> 이다
_TARGET_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,62}$")
_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,252}$")
_ENV_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_EXTRA_ENGINES = {"postgresql": ("postgres", 5432), "mysql": ("mysql", 3306)}
MAX_EXTRA_TARGETS = 8
# 오류 메시지에 비밀번호가 섞여 나가지 않도록 읽은 비밀번호를 모아 두고 가린다
_SENSITIVE: set[str] = set()


# ───────────────────────────── 공통 ─────────────────────────────

def _secret(arn: str) -> dict:
    """에이전트 계정 시크릿(JSON)을 읽고 비밀번호 형식을 검증."""
    s = json.loads(_sm.get_secret_value(SecretId=arn)["SecretString"])
    if not _PW_RE.match(s.get("password", "")):
        raise ValueError(f"시크릿 비밀번호 형식이 예상과 다릅니다 (영숫자 24~128자): {arn}")
    _SENSITIVE.add(s["password"])
    if not _USER_RE.fullmatch(s.get("username", "")):
        raise ValueError("Agent database username must contain only lowercase letters, digits, and underscores (2-32 characters)")
    return s


def _redact(text: str) -> str:
    for v in _SENSITIVE:
        if v:
            text = text.replace(v, "****")
    return text


def _master_credentials(engine: str, secret_id: str | None = None) -> tuple[str, str]:
    """엔진별 시크릿을 우선 사용하고 공통 시크릿 형식도 유지합니다. secret_id 를 주면 그 시크릿만 읽습니다 (추가 대상)."""
    secret_id = secret_id or os.environ.get(f"{engine}_MASTER_SECRET_ID") or os.environ["MASTER_SECRET_ID"]
    raw = _sm.get_secret_value(SecretId=secret_id)["SecretString"]
    username = os.environ["MASTER_USERNAME"]
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and "password" in obj:
            if not isinstance(obj["password"], str) or not obj["password"]:
                raise ValueError("Master secret must contain a non-empty password")
            _SENSITIVE.add(obj["password"])
            return obj.get("username") or username, obj["password"]
    except json.JSONDecodeError:
        pass
    if not raw:
        raise ValueError("Master secret is empty")
    _SENSITIVE.add(raw)
    return username, raw


def _run_steps(cur, steps: list[tuple[str, str, tuple | None, bool]]) -> list[str]:
    """(라벨, SQL, 파라미터, 필수 여부) 순서대로 실행. 선택 단계 실패는 경고로만 남긴다."""
    warnings = []
    for label, stmt, params, required in steps:
        try:
            cur.execute(stmt, params) if params is not None else cur.execute(stmt)
        except Exception as e:  # 선택 권한(엔진/버전에 따라 없을 수 있음)은 계속 진행
            if required:
                raise RuntimeError(f"{label} 실패: {type(e).__name__}: {_redact(str(e))}") from None
            logger.warning("optional step failed: %s: %s", label, _redact(str(e)))
            warnings.append(f"{label}: {type(e).__name__}")
    return warnings


# ───────────────────────────── Aurora PostgreSQL ─────────────────────────────

def _pg_create_role_sql(role: str):
    """CREATE ROLE <역할> LOGIN PASSWORD %s. 역할 이름은 sql.Identifier 로 인용하고 비밀번호는 실행할 때 바인딩한다."""
    from psycopg2 import sql

    if not _USER_RE.fullmatch(role or ""):
        raise ValueError("Agent database username must contain only lowercase letters, digits, and underscores (2-32 characters)")
    return sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s").format(sql.Identifier(role))


def _bootstrap_postgresql(master_user: str, master_pw: str, ro: dict | None = None, ac: dict | None = None) -> dict:
    import psycopg2
    from psycopg2 import sql

    # ro · ac 를 주지 않으면 스택이 만든 엔진 단위 시크릿을 쓴다. 추가 대상은 그 DB 의 시크릿을 넘긴다
    ro = ro or _secret(os.environ["PG_READONLY_SECRET_ARN"])
    ac = ac or _secret(os.environ["PG_ACTION_SECRET_ARN"])
    conn = psycopg2.connect(host=ro["host"], port=ro.get("port", 5432), dbname=ro.get("dbname", "postgres"),
                            user=master_user, password=master_pw, connect_timeout=10, sslmode="require")
    conn.autocommit = True
    warnings: list[str] = []
    try:
        with conn.cursor() as cur:
            existing = {}
            for role, secret in ((ro["username"], ro), (ac["username"], ac)):
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                existing[role] = bool(cur.fetchone())
                if existing[role]:
                    # Do not rotate a pre-existing installation's account. Only a
                    # matching generated secret proves that this stack owns it.
                    try:
                        check = psycopg2.connect(
                            host=secret["host"], port=secret.get("port", 5432),
                            dbname=secret.get("dbname", "postgres"), user=role,
                            password=secret["password"], connect_timeout=10, sslmode="require")
                        check.close()
                    except Exception:
                        raise RuntimeError(f"Existing PostgreSQL role {role} belongs to another installation; no password changed") from None
            for role, secret in ((ro["username"], ro), (ac["username"], ac)):
                if not existing[role]:
                    cur.execute(_pg_create_role_sql(role), (secret["password"],))

            ro_id, ac_id = sql.Identifier(ro["username"]), sql.Identifier(ac["username"])
            g = lambda tpl, ident: sql.SQL(tpl).format(ident)  # noqa: E731
            steps = [
                # pg_stat_statements 는 Top SQL 도구에 필요 (이미 있으면 그대로)
                ("pg_stat_statements", "CREATE EXTENSION IF NOT EXISTS pg_stat_statements", None, False),
                # 진단 계정: 통계/카탈로그 + EXPLAIN 대상 테이블 조회, 세션 기본 read-only
                ("ro pg_monitor", g("GRANT pg_monitor TO {}", ro_id), None, True),
                ("ro pg_read_all_data", g("GRANT pg_read_all_data TO {}", ro_id), None, True),
                ("ro read_only", g("ALTER ROLE {} SET default_transaction_read_only = on", ro_id), None, True),
                ("ro statement_timeout", g("ALTER ROLE {} SET statement_timeout = '30s'", ro_id), None, True),
                ("ro lock_timeout", g("ALTER ROLE {} SET lock_timeout = '3s'", ro_id), None, True),
                ("ro idle_tx_timeout", g("ALTER ROLE {} SET idle_in_transaction_session_timeout = '60s'", ro_id), None, True),
                ("ro conn limit", g("ALTER ROLE {} CONNECTION LIMIT 10", ro_id), None, True),
                # 조치 계정: VACUUM/ANALYZE/REINDEX(pg_maintain, PG16+), 세션 종료(pg_signal_backend)
                #   workshop_loadgen 멤버십은 주지 않는다 → pg-loadgen-init.sh 의 권한 점검이 실패하기 때문.
                #   그래서 PG CREATE INDEX(테이블 소유 권한 필요)는 이 계정으로 할 수 없다 (S3 에서 별도 결정).
                ("ac pg_monitor", g("GRANT pg_monitor TO {}", ac_id), None, True),
                ("ac pg_maintain", g("GRANT pg_maintain TO {}", ac_id), None, True),
                ("ac pg_signal_backend", g("GRANT pg_signal_backend TO {}", ac_id), None, True),
                # pg_maintain 은 스키마 USAGE 를 주지 않는다 → 이름으로 테이블을 찾지 못해
                #   "permission denied for schema ..." 로 VACUUM 이 실패했다 (2026-11-02 E2E).
                #   pg_read_all_data 는 모든 스키마의 USAGE 를 준다 (나중에 만든 스키마와 다른 데이터베이스 포함. 테이블
                #   조회 권한도 함께 온다: 읽기 계정이 이미 가진 범위와 같다). 2026-12-04 까지는 이름이 workshop_ 로
                #   시작하는 스키마에만 USAGE 를 줘서 그 밖의 스키마에서는 승인한 조치가 실행되지 않았다.
                ("ac pg_read_all_data", g("GRANT pg_read_all_data TO {}", ac_id), None, True),
                ("ac statement_timeout", g("ALTER ROLE {} SET statement_timeout = '10min'", ac_id), None, True),
                ("ac lock_timeout", g("ALTER ROLE {} SET lock_timeout = '5s'", ac_id), None, True),
                ("ac conn limit", g("ALTER ROLE {} CONNECTION LIMIT 3", ac_id), None, True),
            ]
            warnings = _run_steps(cur, steps)
    finally:
        conn.close()
    return {"engine": "postgresql", "host": ro["host"], "users": [ro["username"], ac["username"]],
            "warnings": warnings}


# ───────────────────────────── Aurora MySQL ─────────────────────────────

# 테이블 권한을 주지 않는 스키마. 전역(*.*) 부여나 `%` 패턴은 여기까지 닿으므로 쓰지 않는다
MYSQL_SYSTEM_SCHEMAS = frozenset({"mysql", "sys", "performance_schema", "information_schema", "ndbinfo"})


def _mysql_user_schemas(cur) -> list[str]:
    """마스터 계정이 보는 스키마 가운데 시스템 스키마를 뺀 것 (이름순)."""
    cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA")
    names = [(row["SCHEMA_NAME"] if isinstance(row, dict) else row[0]) for row in cur.fetchall()]
    return sorted(name for name in names if isinstance(name, str) and name.lower() not in MYSQL_SYSTEM_SCHEMAS)


def _mysql_literal_schema_names(cur) -> bool:
    """partial_revokes 가 켜져 있으면 GRANT 의 스키마 이름에서 `_` 와 `%` 가 글자 그대로다 (꺼져 있으면 와일드카드)."""
    try:
        cur.execute("SELECT @@partial_revokes")
        row = cur.fetchone()
    except Exception:           # 이 변수가 없는 버전 (8.0.16 미만): 와일드카드로 해석한다
        return False
    value = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else 0
    return str(value).strip().lower() in ("1", "on", "true")


def _mysql_schema_on(schema: str, literal: bool) -> str:
    """GRANT ... ON 뒤에 쓸 `스키마`.* — 정확히 그 스키마만 가리키게 한다."""
    name = schema
    if not literal:             # 와일드카드로 해석되는 글자를 글자 그대로로 만든다 (shop_db 가 shopXdb 까지 가리키지 않게)
        name = name.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
    return "`" + name.replace("`", "``") + "`.*"


def _bootstrap_mysql(master_user: str, master_pw: str, ro: dict | None = None, ac: dict | None = None) -> dict:
    import pymysql

    ro = ro or _secret(os.environ["MYSQL_READONLY_SECRET_ARN"])
    ac = ac or _secret(os.environ["MYSQL_ACTION_SECRET_ARN"])
    conn = pymysql.connect(host=ro["host"], port=int(ro.get("port", 3306)), user=master_user, password=master_pw,
                           connect_timeout=10, autocommit=True, ssl={"ssl": {}})
    warnings: list[str] = []
    try:
        with conn.cursor() as cur:
            existing = {}
            for user, secret in ((ro["username"], ro), (ac["username"], ac)):
                cur.execute("SELECT 1 FROM mysql.user WHERE User = %s AND Host = '%%'", (user,))
                existing[user] = bool(cur.fetchone())
                if existing[user]:
                    try:
                        check = pymysql.connect(
                            host=secret["host"], port=int(secret.get("port", 3306)),
                            user=user, password=secret["password"], connect_timeout=10,
                            ssl={"ssl": {}})
                        check.close()
                    except Exception:
                        raise RuntimeError(f"Existing MySQL user {user} belongs to another installation; no password changed") from None
            for user, secret in ((ro["username"], ro), (ac["username"], ac)):
                if not existing[user]:
                    cur.execute("CREATE USER %s@'%%' IDENTIFIED BY %s", (user, secret["password"]))

            steps = [
                # 진단 계정: 전체 데이터 SELECT(*.*)는 mysql.user 해시까지 읽히므로 주지 않는다
                ("ro process", "GRANT PROCESS, REPLICATION CLIENT ON *.* TO 'dbagent_readonly'@'%'", None, True),
                ("ro perf_schema", "GRANT SELECT ON performance_schema.* TO 'dbagent_readonly'@'%'", None, True),
                ("ro sys", "GRANT SELECT, EXECUTE ON sys.* TO 'dbagent_readonly'@'%'", None, True),
                ("ro innodb_index_stats", "GRANT SELECT ON mysql.innodb_index_stats TO 'dbagent_readonly'@'%'", None, True),
                ("ro innodb_table_stats", "GRANT SELECT ON mysql.innodb_table_stats TO 'dbagent_readonly'@'%'", None, True),
                ("ro max conn", "ALTER USER 'dbagent_readonly'@'%' WITH MAX_USER_CONNECTIONS 10", None, True),
                # 조치 계정: ANALYZE/OPTIMIZE(SELECT+INSERT), 온라인 인덱스(ALTER, INDEX), 차단 세션 KILL
                ("ac process", "GRANT PROCESS ON *.* TO 'dbagent_action'@'%'", None, True),
                ("ac perf_schema", "GRANT SELECT ON performance_schema.* TO 'dbagent_action'@'%'", None, True),
                # 다른 계정 세션 KILL 에 필요. Aurora 마스터가 위임 못 하면 경고로 남김 (조치는 S3 에서 검증)
                ("ac connection_admin", "GRANT CONNECTION_ADMIN ON *.* TO 'dbagent_action'@'%'", None, False),
                ("ac max conn", "ALTER USER 'dbagent_action'@'%' WITH MAX_USER_CONNECTIONS 3", None, True),
            ]
            # Names have already passed the strict identifier allowlist in _secret.
            steps = [(label, stmt.replace("dbagent_readonly", ro["username"]).replace("dbagent_action", ac["username"]),
                      params, required) for label, stmt, params, required in steps]
            # 사용자 스키마마다: 읽기 계정은 조회, 조치 계정은 ANALYZE/OPTIMIZE(SELECT+INSERT) · 온라인 인덱스(ALTER, INDEX).
            #   한 스키마의 부여가 실패해도 나머지는 계속한다 (경고로 남긴다). 전부 실패하면 조치 계정이 쓸모없으므로 멈춘다.
            schemas = _mysql_user_schemas(cur)
            literal = _mysql_literal_schema_names(cur)
            for schema in schemas:
                on = _mysql_schema_on(schema, literal)
                steps.append((f"ro schema {schema}", f"GRANT SELECT, SHOW VIEW ON {on} TO '{ro['username']}'@'%'", None, False))
                steps.append((f"ac schema {schema}", f"GRANT SELECT, INSERT, ALTER, INDEX ON {on} TO '{ac['username']}'@'%'", None, False))
            warnings = _run_steps(cur, steps)
            refused = [w for w in warnings if w.startswith("ac schema ")]
            if schemas and len(refused) == len(schemas):
                raise RuntimeError(f"MySQL 조치 계정에 스키마 권한을 하나도 주지 못했습니다 ({len(schemas)}개 모두 실패)")
    finally:
        conn.close()
    return {"engine": "mysql", "host": ro["host"], "users": [ro["username"], ac["username"]],
            "warnings": warnings}


# ───────────────────────────── RDS SQL Server ─────────────────────────────

def _mssql_create_login_sql(username: str) -> str:
    """CREATE LOGIN [<이름>] WITH PASSWORD = %s. 이름은 _USER_RE (소문자 · 숫자 · _) 로 검증한 것만 넣는다
    (대괄호를 닫을 문자가 없다). 비밀번호는 실행할 때 바인딩한다."""
    if not _USER_RE.fullmatch(username or ""):
        raise ValueError("Agent database username must contain only lowercase letters, digits, and underscores (2-32 characters)")
    return "CREATE LOGIN [" + username + "] WITH PASSWORD = %s"


def _bootstrap_sqlserver(master_user: str, master_pw: str) -> dict:
    import pymssql

    ro = _secret(os.environ["MSSQL_READONLY_SECRET_ARN"])
    conn = pymssql.connect(server=ro["host"], port=str(ro.get("port", 1433)), user=master_user, password=master_pw,
                           database="master", login_timeout=10, timeout=60, autocommit=True)
    warnings: list[str] = []
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM sys.server_principals WHERE name = %s", (ro["username"],))
        exists = cur.fetchone() is not None
        # CREATE/ALTER LOGIN 은 파라미터를 못 받는 DDL 이지만 pymssql 은 클라이언트 측 치환이므로
        # 검증된 영숫자 비밀번호가 문자열 리터럴로 들어간다
        if exists:
            try:
                check = pymssql.connect(
                    server=ro["host"], port=str(ro.get("port", 1433)),
                    user=ro["username"], password=ro["password"],
                    database="master", login_timeout=10, timeout=30)
                check.close()
            except Exception:
                raise RuntimeError(f"Existing SQL Server login {ro['username']} belongs to another installation; no password changed") from None
        else:
            cur.execute(_mssql_create_login_sql(ro["username"]), (ro["password"],))
        steps = [
            ("ro view server state", "GRANT VIEW SERVER STATE TO [dbagent_readonly]", None, True),
            ("ro view any definition", "GRANT VIEW ANY DEFINITION TO [dbagent_readonly]", None, False),
        ]
        steps = [(label, stmt.replace("dbagent_readonly", ro["username"]), params, required)
                 for label, stmt, params, required in steps]
        warnings = _run_steps(cur, steps)
    finally:
        conn.close()
    return {"engine": "sqlserver", "host": ro["host"], "users": [ro["username"]], "warnings": warnings}


# ───────────────────────────── 추가 대상 (DB 마다 계정 시크릿) ─────────────────────────────

def extra_targets(raw: str | None = None) -> list[dict]:
    """EXTRA_TARGETS (JSON 목록) → 검증한 추가 대상. 항목: engine · id · host · port · master_secret_arn.

    형식이 하나라도 어긋나면 아무 DB 에도 접속하지 않도록 예외를 낸다.
    """
    raw = (os.environ.get("EXTRA_TARGETS", "") if raw is None else raw).strip()
    if not raw or raw == "[]":
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        raise ValueError("EXTRA_TARGETS is not valid JSON") from None
    if not isinstance(items, list) or len(items) > MAX_EXTRA_TARGETS:
        raise ValueError(f"EXTRA_TARGETS must be a list of at most {MAX_EXTRA_TARGETS} targets")
    out, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("EXTRA_TARGETS items must be objects")
        engine, target_id = item.get("engine"), item.get("id")
        host, port, master = item.get("host"), item.get("port"), item.get("master_secret_arn")
        if engine not in _EXTRA_ENGINES or not isinstance(target_id, str) or not _TARGET_ID_RE.fullmatch(target_id) \
                or not isinstance(host, str) or not _HOST_RE.fullmatch(host) \
                or not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535 \
                or not isinstance(master, str) or not master.startswith("arn:") or ":secretsmanager:" not in master:
            raise ValueError("EXTRA_TARGETS item has a missing or malformed field")
        if target_id in seen:
            raise ValueError("EXTRA_TARGETS lists a target twice")
        seen.add(target_id)
        out.append({"engine": engine, "id": target_id, "host": host, "port": port, "master_secret_arn": master})
    return out


def _retry_denied(call, attempts: int = 6, wait: float = 5.0):
    """추가 대상의 정책은 이 Lambda 를 부르기 직전에 역할에 붙는다. 권한이 아직 퍼지지 않아 거부되면 잠깐 뒤에 다시 해 본다
    (AccessDenied 만. 다른 오류는 그대로 낸다)."""
    for attempt in range(attempts):
        try:
            return call()
        except Exception as e:
            code = ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code")
            if code != "AccessDeniedException" or attempt == attempts - 1:
                raise
            time.sleep(wait)


def extra_secret_name(target_id: str, role: str) -> str:
    """추가 대상의 계정 시크릿 이름: <환경 이름>/db/<DB 식별자>/<readonly|action>."""
    env = os.environ.get("ENV_NAME", "")
    if not _ENV_NAME_RE.fullmatch(env) or not _TARGET_ID_RE.fullmatch(target_id) or role not in ("readonly", "action"):
        raise ValueError("cannot name the account secret of an extra target")
    return f"{env}/db/{target_id}/{role}"


def _new_password() -> str:
    """CFN GenerateSecretString(ExcludePunctuation, 32자)과 같은 모양의 비밀번호."""
    alphabet = string.ascii_letters + string.digits
    while True:
        value = "".join(_random.choice(alphabet) for _ in range(32))
        if any(c.islower() for c in value) and any(c.isupper() for c in value) and any(c.isdigit() for c in value):
            return value


def _ensure_extra_secret(target: dict, role: str, username: str) -> dict:
    """추가 대상의 계정 시크릿을 읽고, 없으면 만든다. 있는 시크릿의 비밀번호는 바꾸지 않는다 (주소만 맞춘다)."""
    name = extra_secret_name(target["id"], role)
    dialect, _ = _EXTRA_ENGINES[target["engine"]]
    # 모양은 스택이 만드는 엔진 단위 시크릿과 같다 (template.yaml 의 SecretStringTemplate): 도구들이 dbname 으로 접속한다.
    # MySQL 조치 계정은 mysql 스키마에 권한이 없어서, dbname 이 없으면 (도구의 기본값 mysql) 접속이 거부된다
    wanted = {"username": username, "engine": dialect, "host": target["host"], "port": target["port"],
              "dbname": "postgres" if target["engine"] == "postgresql" else "information_schema"}
    try:
        current = json.loads(_retry_denied(lambda: _sm.get_secret_value(SecretId=name))["SecretString"])
    except _sm.exceptions.ResourceNotFoundException:
        current = None
    if current is None:
        value = dict(wanted, password=_new_password())
        _retry_denied(lambda: _sm.create_secret(
            Name=name, SecretString=json.dumps(value),
            Description=f"{username} on {target['id']} (managed by the {os.environ.get('ENV_NAME', '')} bootstrap Lambda)",
            Tags=[{"Key": "dbops:env", "Value": os.environ.get("ENV_NAME", "")},
                  {"Key": "dbops:target", "Value": target["id"]}]))
    else:
        if not isinstance(current, dict) or current.get("username") != username:
            # 다른 계정 이름으로 만든 시크릿: 덮어쓰지 않는다 (그 계정이 DB 에 남아 있을 수 있다)
            raise RuntimeError(f"account secret of {target['id']} holds a different username; nothing changed")
        value = dict(current, **wanted)
        if value != current:
            _retry_denied(lambda: _sm.put_secret_value(SecretId=name, SecretString=json.dumps(value)))
    if not _PW_RE.match(value.get("password", "")):
        raise ValueError(f"시크릿 비밀번호 형식이 예상과 다릅니다 (영숫자 24~128자): {name}")
    _SENSITIVE.add(value["password"])
    if not _USER_RE.fullmatch(value.get("username", "")):
        raise ValueError("Agent database username must contain only lowercase letters, digits, and underscores (2-32 characters)")
    return value


#: 계정 시크릿에 적어 두는 표시: 이 실행 버전(RunVersion)으로 이 주소의 DB 에 계정을 만들었다
_APPLIED_KEY = "bootstrap_applied"


def _applied_mark(target: dict, run_version: str) -> str:
    return f"{run_version}@{target['host']}:{target['port']}"


def _unreachable(host: str, port) -> bool:
    """DB 에 TCP 연결조차 되지 않는지 (이름이 없어졌거나, 받지 않거나, 시간 초과)."""
    try:
        socket.create_connection((host, int(port)), timeout=5).close()
        return False
    except OSError:
        return True


def _bootstrap_extra(target: dict, run_version: str = "") -> dict:
    """추가 대상 하나: 그 DB 의 마스터 시크릿으로 접속해, 그 DB 의 시크릿에 맞춰 계정을 만든다.

    run_version (CloudFormation 요청의 RunVersion) 을 주면, 끝난 뒤 두 계정 시크릿에 "이 실행 버전으로 이 주소에 적용함"
    표시를 남긴다. 그 표시가 이미 있는 DB 에 지금 연결조차 되지 않으면 (DB 가 지워졌거나 멈춰 있다) 실패로 만들지
    않는다: 업데이트가 실패하면 CloudFormation 이 이전 목록으로 Update 를 한 번 더 보내는데 (되돌리기), 그 목록의 DB 가
    그 사이에 지워졌다고 되돌리기까지 실패하면 스택이 UPDATE_ROLLBACK_FAILED 에서 멈춘다. 연결은 되는데 실패하면
    (비밀번호 · 권한 · SQL) 전과 같이 실패다. 실행 버전을 올린 재실행은 표시가 달라 전과 같이 엄격하다.
    """
    ro = _ensure_extra_secret(target, "readonly", os.environ["READONLY_USERNAME"])
    ac = _ensure_extra_secret(target, "action", os.environ["ACTION_USERNAME"])
    mark = _applied_mark(target, run_version) if run_version else ""
    applied = bool(mark) and ro.get(_APPLIED_KEY) == mark and ac.get(_APPLIED_KEY) == mark
    try:
        master = _retry_denied(lambda: _master_credentials("", target["master_secret_arn"]))
        fn = _bootstrap_postgresql if target["engine"] == "postgresql" else _bootstrap_mysql
        result = dict(fn(*master, ro=ro, ac=ac), target=target["id"])
    except Exception as e:
        if not (applied and _unreachable(target["host"], target["port"])):
            raise
        logger.warning("extra target %s was applied before and cannot be reached now; not re-checked: %s",
                       target["id"], type(e).__name__)
        return {"engine": target["engine"], "host": target["host"], "users": [ro["username"], ac["username"]],
                "warnings": [f"unreachable, not re-checked ({type(e).__name__})"], "target": target["id"],
                "unreachable": True}
    if mark:
        for role, value in (("readonly", ro), ("action", ac)):
            if value.get(_APPLIED_KEY) != mark:
                body = json.dumps(dict(value, **{_APPLIED_KEY: mark}))
                _retry_denied(lambda name=extra_secret_name(target["id"], role), body=body:
                              _sm.put_secret_value(SecretId=name, SecretString=body))
    return result


def delete_extra_secrets(target_ids) -> list[str]:
    """추가 대상의 계정 시크릿을 복구 기간 없이 지운다 (DB 계정은 남긴다). 지우지 못한 이름을 돌려준다."""
    failed = []
    for target_id in target_ids:
        for role in ("readonly", "action"):
            try:
                name = extra_secret_name(target_id, role)
                _sm.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
            except Exception as e:  # 이미 없으면 지울 것이 없다. 그 밖의 실패는 이름만 남긴다
                if type(e).__name__ != "ResourceNotFoundException":
                    logger.error("could not delete an extra account secret: %s/%s: %s", target_id, role, type(e).__name__)
                    failed.append(f"{target_id}/{role}")
    return failed


def _target_ids(properties) -> list[str]:
    """Custom Resource 속성의 ExtraTargets(JSON 문자열) → 식별자 목록. 읽지 못하면 빈 목록."""
    try:
        return [t["id"] for t in extra_targets(str((properties or {}).get("ExtraTargets") or ""))]
    except ValueError:
        return []


# ───────────────────────────── 실행 / CFN 응답 ─────────────────────────────

#: (환경 변수 접두사, 엔진 이름, 실행 함수). 스택이 켠 엔진에만 <접두사>_READONLY_SECRET_ARN 을 넣는다
#: (template.yaml 의 EnablePostgreSQL / EnableMySQL / EnableSQLServer).
ENGINE_STEPS = (("PG", "postgresql", _bootstrap_postgresql), ("MYSQL", "mysql", _bootstrap_mysql),
                ("MSSQL", "sqlserver", _bootstrap_sqlserver))


def _retired_ids(properties) -> list[str]:
    """Custom Resource 속성의 ExtraRetiredTargets (쉼표로 이은 DB 식별자) → 식별자 목록. 모양이 다른 항목은 버린다."""
    raw = str((properties or {}).get("ExtraRetiredTargets") or "")
    return [item for item in (part.strip() for part in raw.split(",")) if _TARGET_ID_RE.fullmatch(item)]


def enabled_steps() -> list:
    """이 스택이 쓰기로 한 엔진의 단계. 읽기 전용 계정 시크릿 변수가 있는 엔진이 켜진 엔진이다."""
    return [step for step in ENGINE_STEPS if os.environ.get(f"{step[0]}_READONLY_SECRET_ARN")]


def run(extra: str | None = None, run_version: str = "") -> dict:
    """켜진 엔진을 모두 실행. 한 엔진이 실패해도 나머지는 시도하고, 실패가 있으면 예외.

    꺼 둔 엔진은 건드리지 않는다: 마스터 시크릿을 읽지 않고 접속하지도 않는다 (공통 마스터 시크릿으로 넘어가지 않는다).
    extra: 추가 대상 목록 (JSON). 주지 않으면 환경 변수 EXTRA_TARGETS 를 쓴다 (직접 호출).
    run_version: CloudFormation 요청의 RunVersion (_bootstrap_extra 의 설명). 직접 호출에는 없다.
    """
    steps = enabled_steps()
    extras = extra_targets(extra)
    if not steps and not extras:
        raise RuntimeError("no database engine is enabled for this stack")
    results, errors = [], []
    for engine, _, fn in steps:
        try:
            results.append(fn(*_master_credentials(engine)))
        except Exception as e:
            # 스택 트레이스에 SQL/비밀번호가 남지 않도록 메시지만 가려서 기록
            msg = f"{fn.__name__.replace('_bootstrap_', '')}: {type(e).__name__}: {_redact(str(e))}"
            logger.error("bootstrap failed: %s", msg)
            errors.append(msg)
    extra_results = []
    for target in extras:
        try:
            extra_results.append(_bootstrap_extra(target, run_version))
        except Exception as e:
            msg = f"{target['id']}: {type(e).__name__}: {_redact(str(e))}"
            logger.error("bootstrap failed: %s", msg)
            errors.append(msg)
    summary = {"ok": [r["engine"] for r in results],
               "warnings": {**{r["engine"]: r["warnings"] for r in results if r["warnings"]},
                            **{r["target"]: r["warnings"] for r in extra_results if r["warnings"]}},
               "errors": errors,
               "skipped": [step[1] for step in ENGINE_STEPS if step not in steps],
               "extra": [r["target"] for r in extra_results if not r.get("unreachable")],
               # 전에 계정을 만든 DB 인데 지금은 연결되지 않아 다시 확인하지 않은 것
               "unreachable": [r["target"] for r in extra_results if r.get("unreachable")]}
    logger.info(json.dumps(summary, ensure_ascii=False))
    if errors:
        raise RuntimeError("; ".join(errors))
    return summary


def _open_https(request, *, timeout):
    """https 주소만 연다 (urlopen 기본 opener 와 같은 프록시 · 리디렉트 · HTTP 오류 처리와 기본 SSL 검증).
    file:// · ftp:// · data: 처리기가 없어 리디렉트로도 그쪽 주소는 열리지 않는다."""
    scheme = urllib.parse.urlsplit(request.full_url).scheme.lower()
    if scheme != "https":
        raise urllib.error.URLError(f"ResponseURL must be https (scheme={scheme or '-'})")
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor(), urllib.request.HTTPSHandler()):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)


def _cfn_respond(event: dict, context, status: str, data: dict | None = None, reason: str = "",
                 physical_id: str | None = None) -> None:
    body = json.dumps({
        "Status": status,
        "Reason": (reason or f"See CloudWatch Logs: {context.log_stream_name}")[:1000],
        "PhysicalResourceId": physical_id or event.get("PhysicalResourceId") or _PHYSICAL_ID,
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data or {},
    }).encode()
    req = urllib.request.Request(event["ResponseURL"], data=body, method="PUT",
                                 headers={"Content-Type": "", "Content-Length": str(len(body))})
    with _open_https(req, timeout=30) as resp:  # CFN 이 준 사전 서명 S3 URL (https)
        logger.info("cfn response sent: %s %s", status, resp.status)


def lambda_handler(event: dict, context):
    # 직접 호출 (CFN 외 재실행/점검)
    if "RequestType" not in event:
        return run()

    try:
        if event["RequestType"] == "Delete" and event.get("PhysicalResourceId") == _NOT_CREATED_ID:
            # 만들기가 실패한 리소스를 CloudFormation 이 치우는 중이다: 아무것도 지우지 않는다 (위 _NOT_CREATED_ID 의 설명)
            _cfn_respond(event, context, "SUCCESS", {"Summary": "delete: nothing was created"})
            return
        if event["RequestType"] == "Delete":
            # 계정은 남겨 둔다 (스택 삭제가 DB 상태 때문에 실패하지 않도록). 필요 시 수동 DROP.
            # 추가 대상의 계정 시크릿은 이 Lambda 가 만든 것이므로 여기서 지운다 (CFN 이 지워 주지 않는다).
            # 지금의 추가 대상과, 전에 추가 대상이었다가 목록에서 빠진 DB 의 것까지.
            properties = event.get("ResourceProperties")
            failed = delete_extra_secrets(dict.fromkeys(_target_ids(properties) + _retired_ids(properties)))
            text = "delete: accounts retained"
            if failed:
                text += f"; secrets not deleted: {','.join(failed)}"
            _cfn_respond(event, context, "SUCCESS", {"Summary": text[:3500]})
            return
        # 목록에서 뺀 추가 대상의 계정 시크릿은 여기서 지우지 않는다: 계정이 그 DB 에 남아 있고, 그 DB 를 다시 더하면
        # 이 시크릿의 비밀번호로 계정이 이 스택의 것임을 확인한다. 스택을 지울 때 지운다 (위의 Delete).
        # 추가 대상은 요청에 적힌 목록을 쓴다 (함수의 환경 변수가 아니라). 업데이트가 실패하면 CloudFormation 이 이전 속성으로
        # Update 를 한 번 더 보내는데 (되돌리기), 그때 함수 설정이 이미 되돌려졌는지는 순서에 달려 있다
        properties = event.get("ResourceProperties") or {}
        summary = run(str(properties.get("ExtraTargets") or "[]"), str(properties.get("RunVersion") or ""))
        text = f"ok={','.join(summary['ok'])}"
        if summary.get("extra"):
            text += f" extra={','.join(summary['extra'])}"
        if summary.get("unreachable"):
            text += f" unreachable={','.join(summary['unreachable'])}"
        if summary["skipped"]:          # 꺼 둔 엔진이 있을 때만 적는다 (세 엔진을 다 쓰면 문장이 예전과 같다)
            text += f" skipped={','.join(summary['skipped'])}"
        if summary["warnings"]:
            text += f" warnings={json.dumps(summary['warnings'], ensure_ascii=False)}"
        _cfn_respond(event, context, "SUCCESS", {"Summary": text[:3500]})
    except Exception as e:
        _cfn_respond(event, context, "FAILED", reason=_redact(f"{type(e).__name__}: {e}"),
                     physical_id=_NOT_CREATED_ID if event.get("RequestType") == "Create" else None)
