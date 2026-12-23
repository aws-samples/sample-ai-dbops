"""Daily 수집 어댑터 — 읽기 전용, 고정 카탈로그 질의만 수행한다.

계약(runtime.decorate 와 일치)
- :func:`collect` 는 ``dbops_daily_<이름> <숫자>`` 스칼라 한 줄씩만 돌려준다.
  라벨/HELP/TYPE 를 붙이지 않는다 — 대상 식별 라벨은 runtime 이 붙인다.
  따라서 스키마명·파일명·세그먼트명 같은 DB 식별자가 출력에 들어갈 경로 자체가 없다.
- 질의는 모듈 상수로 고정된 집계 SELECT 뿐이다(임의 SQL 없음, 결과는 항상 1행).
  MySQL 만 대상 스키마를 **바인드 파라미터**로 제한한다(문자열 조립 없음).
- TLS 는 항상 암호화 + 서버 인증서/호스트명 검증이다. 끌 수 있는 옵션이 없다.
  검증에 쓰는 CA 는 엔진별로 '어떻게 적용되는지'가 다르므로 아래처럼 명시한다
  (적용되지 않는 설정을 조용히 받아들이지 않는다):
    mysql       ssl.SSLContext 를 직접 만들어 전달(CERT_REQUIRED + check_hostname).
                pymysql 의 ssl={{...}} dict 경로는 ca 가 없으면 verify_mode 가 CERT_NONE 이
                되므로 쓰지 않는다.
    postgresql  libpq 는 sslrootcert 가 없으면 ~/.postgresql/root.crt 를 본다(비루트 홈에는
                없다). 따라서 ca_file 또는 libpq>=16 의 'system' 을 **항상 명시**한다.
    sqlserver   msodbcsql18 은 OS 신뢰 저장소로만 체인을 검증한다(ServerCertificate 는 CA
                체인 검증이 아니라 인증서 파일 고정). 그래서 ``tls.ca_file`` 을 **거부**한다.
    oracle      oracledb thin 모드에 SSLContext 를 전달한다.
    redis       ssl_cert_reqs=required + ssl_check_hostname, ca_file 지정 시 ssl_ca_certs.
- 드라이버는 엔진별 **지연 import**. 없으면 ``driver_unavailable`` 로 fail-closed 된다
  (오프라인 테스트는 sys.modules 에 가짜 드라이버를 넣어 검증한다).
- 모든 접속은 읽기 전용 세션으로 열고, 성공·실패와 무관하게 finally 에서 rollback → close 한다.
- 예외에는 자격증명·DSN·드라이버 원문을 담지 않는다. :func:`classify` 가 만든 고정 분류만 남는다.

한계(과장 금지)
- 이 모듈은 '하루 1회 요약 스냅샷'만 수집한다. 상시 exporter 메트릭을 대체하거나
  심층 메트릭을 daily 로 이전하지 않는다.
- Redis 는 서버 측 질의 취소 수단이 없어 소켓 타임아웃만 적용된다.
- 1회 수집 전체 시간의 증명된 상한은 없다(DNS·TCP·TLS·소켓 read 가 누적될 수 있다).
  상한은 CronJob ``activeDeadlineSeconds`` 같은 프로세스 외부 수단으로 강제한다.
- 실제 DB·AWS 접속으로 검증한 적이 없다. 테스트는 주입된 가짜 드라이버만 쓴다.
"""
from __future__ import annotations

import math
import os
import re
from typing import Any, NamedTuple

SUPPORTED_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "redis")
DEFAULT_TIMEOUT_SECONDS = 20
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 60
CONNECT_TIMEOUT_CAP_SECONDS = 10
MAX_ROWS = 1000          # 절대 상한(계약). 고정 질의는 항상 1행이므로 초과는 오류다.
MAX_METRICS = 100        # runtime.decorate 의 상한과 동일
DEFAULT_ODBC_DRIVER = "ODBC Driver 18 for SQL Server"
DEFAULT_PORTS = {"mysql": 3306, "postgresql": 5432, "sqlserver": 1433, "oracle": 1521, "redis": 6379}


class MetricSpec(NamedTuple):
    name: str
    help: str


class Sample(NamedTuple):
    name: str
    value: float


class AdapterError(RuntimeError):
    """수집 실패. ``code`` 는 고정 분류, ``detail`` 은 비밀값 없는 보조 설명."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

    def classification(self) -> str:
        return f"{self.code}: {self.detail}" if self.detail else self.code


# ─────────────────────────────────────────────────────────────────────────────
# 메트릭 카탈로그 (이름은 엔진별로 유일하다)
# ─────────────────────────────────────────────────────────────────────────────
METRICS: dict[str, tuple[MetricSpec, ...]] = {
    "mysql": (
        MetricSpec("dbops_daily_mysql_schema_allocated_bytes", "target schema base-table data+index bytes"),
        MetricSpec("dbops_daily_mysql_schema_data_bytes", "target schema base-table data bytes"),
        MetricSpec("dbops_daily_mysql_schema_index_bytes", "target schema base-table index bytes"),
        MetricSpec("dbops_daily_mysql_schema_table_count", "target schema base-table count"),
    ),
    "postgresql": (
        MetricSpec("dbops_daily_postgresql_database_size_bytes", "current database size in bytes"),
        MetricSpec("dbops_daily_postgresql_user_table_count", "user tables (relkind r,p) outside system schemas"),
        MetricSpec("dbops_daily_postgresql_user_index_count", "user indexes (relkind i,I) outside system schemas"),
    ),
    "sqlserver": (
        MetricSpec("dbops_daily_sqlserver_database_allocated_bytes", "current database file allocation in bytes"),
        MetricSpec("dbops_daily_sqlserver_database_file_count", "current database file count"),
    ),
    "oracle": (
        MetricSpec("dbops_daily_oracle_user_segment_bytes", "current user segment bytes (USER_SEGMENTS)"),
        MetricSpec("dbops_daily_oracle_user_segment_count", "current user segment count (USER_SEGMENTS)"),
    ),
    "redis": (
        MetricSpec("dbops_daily_redis_used_memory_bytes", "INFO memory used_memory"),
        MetricSpec("dbops_daily_redis_used_memory_rss_bytes", "INFO memory used_memory_rss"),
        MetricSpec("dbops_daily_redis_used_memory_peak_bytes", "INFO memory used_memory_peak"),
        MetricSpec("dbops_daily_redis_maxmemory_bytes", "INFO memory maxmemory"),
        MetricSpec("dbops_daily_redis_mem_fragmentation_ratio", "INFO memory mem_fragmentation_ratio"),
        MetricSpec("dbops_daily_redis_rdb_changes_since_last_save", "INFO persistence rdb_changes_since_last_save"),
        MetricSpec("dbops_daily_redis_rdb_last_save_timestamp_seconds", "INFO persistence rdb_last_save_time"),
        MetricSpec("dbops_daily_redis_rdb_bgsave_in_progress", "INFO persistence rdb_bgsave_in_progress"),
        MetricSpec("dbops_daily_redis_rdb_last_bgsave_ok", "1 when INFO persistence rdb_last_bgsave_status is ok"),
        MetricSpec("dbops_daily_redis_aof_enabled", "INFO persistence aof_enabled"),
        MetricSpec("dbops_daily_redis_aof_rewrite_in_progress", "INFO persistence aof_rewrite_in_progress"),
        MetricSpec("dbops_daily_redis_loading", "INFO persistence loading"),
    ),
}


def supported_engines() -> tuple[str, ...]:
    return SUPPORTED_ENGINES


def metric_names(engine: str) -> tuple[str, ...]:
    if engine not in METRICS:
        raise AdapterError("unsupported_engine", "engine must be one of " + ",".join(SUPPORTED_ENGINES))
    return tuple(spec.name for spec in METRICS[engine])


# ─────────────────────────────────────────────────────────────────────────────
# 고정 질의 (임의 SQL 금지. 전부 1행 집계)
# ─────────────────────────────────────────────────────────────────────────────
MYSQL_SQL = (
    "SELECT COALESCE(SUM(data_length + index_length), 0), COALESCE(SUM(data_length), 0), "
    "COALESCE(SUM(index_length), 0), COUNT(*) "
    "FROM information_schema.tables WHERE table_schema = %s AND table_type = 'BASE TABLE'"
)
POSTGRESQL_SQL = (
    "SELECT pg_catalog.pg_database_size(pg_catalog.current_database()), "
    "(SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')), "
    "(SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relkind IN ('i','I') AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast'))"
)
SQLSERVER_SQL = (
    "SELECT COALESCE(SUM(CAST(size AS bigint)), 0) * 8192, COUNT(*) FROM sys.database_files"
)
ORACLE_SQL = "SELECT COALESCE(SUM(bytes), 0), COUNT(*) FROM user_segments"


# ─────────────────────────────────────────────────────────────────────────────
# 분류·검증 유틸
# ─────────────────────────────────────────────────────────────────────────────
_NUMCTX = r"(?:ORA-|SQLSTATE[ ]?|Error[ ]?|HY|\(|\b)"
_TIMEOUT_RE = re.compile(r"timeout|timed out|HYT00|HYT01|57014|ORA-01013", re.I)
_AUTH_RE = re.compile(r"auth|password|login failed|28000|28P01|ORA-01017|" + _NUMCTX + r"(?:1045|18456)\b|WRONGPASS|NOAUTH", re.I)
_PERM_RE = re.compile(r"permission|denied|privilege|insufficient|42501|ORA-00942|ORA-01031|" + _NUMCTX + r"(?:1142|1143)\b|NOPERM", re.I)
_TLS_RE = re.compile(r"ssl|tls|certificate|verify failed", re.I)
_OBJECT_RE = re.compile(r"does not exist|unknown column|invalid identifier|invalid column|ORA-00904|42S02|42703|" + _NUMCTX + r"(?:1146|208)\b", re.I)
_NET_RE = re.compile(r"could not connect|connection refused|no route|getaddrinfo|name or service|ORA-12541|ORA-12170|08001|08S01|" + _NUMCTX + r"2003\b", re.I)


def classify(exc: BaseException) -> str:
    """드라이버 예외를 비밀값 없는 고정 분류로 축약한다(원문 전파 금지)."""
    if isinstance(exc, AdapterError):
        return exc.classification()
    text = f"{type(exc).__name__} {exc}"
    if _TIMEOUT_RE.search(text):
        return "timeout"
    if _AUTH_RE.search(text):
        return "auth_failed"
    if _PERM_RE.search(text):
        return "permission_denied"
    if _TLS_RE.search(text):
        return "tls_error"
    if _OBJECT_RE.search(text):
        return "catalog_unavailable"
    if _NET_RE.search(text):
        return "connect_failed"
    return "driver_error"


def _fail(exc: BaseException, where: str) -> AdapterError:
    """이미 분류된 AdapterError 는 그대로 전파한다(분류 문자열 이중 포장 금지)."""
    if isinstance(exc, AdapterError):
        return exc
    return AdapterError(classify(exc), where)


_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?$")
# Oracle 서비스명은 타입 지정 접속 파라미터로 들어가지만, DSN 구분자가 섞인 값은 애초에 거부한다.
_ORACLE_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._$-]{0,127}$")


def _valid_host(host: str) -> bool:
    """DNS 라벨/IPv4/대괄호 IPv6 만 허용한다 — ODBC/DSN 구분자 주입 차단."""
    if not host or len(host) > 253:
        return False
    if host.startswith("[") and host.endswith("]"):
        inner = host[1:-1]
        if not inner:
            return False
        try:
            import ipaddress
            ipaddress.ip_address(inner)
            return True
        except ValueError:
            return False
    try:
        import ipaddress
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    labels = host.split(".")
    if any(label == "" for label in labels):
        return False
    return all(_LABEL_RE.match(label) for label in labels)


def _import(module: str):
    try:
        return __import__(module)
    except Exception:
        raise AdapterError("driver_unavailable", f"{module} is not installed in this image") from None


def _tls_context(ca_file: str | None):
    """서버 인증서와 호스트명을 반드시 검증하는 SSLContext 를 만든다.

    ``ca_file`` 이 없으면 시스템 신뢰 저장소를 쓴다. 드라이버가 제공하는 dict 기반 TLS
    옵션(pymysql ``ssl={{...}}`` 등)은 CA 미지정 시 검증을 끄는 구현이 있어 쓰지 않는다.
    """
    import ssl
    try:
        context = ssl.create_default_context(cafile=ca_file)
    except Exception as exc:
        raise _fail(exc, "tls context") from None
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    if not context.get_ca_certs():
        raise AdapterError("tls_ca_missing", "no trusted CA certificate is loaded for verification")
    return context


class _Target(NamedTuple):
    engine: str
    host: str
    port: int
    database: str
    timeout: int
    ca_file: str | None
    odbc_driver: str

    @property
    def connect_timeout(self) -> int:
        return min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout)


def _parse_target(target: Any) -> _Target:
    if not isinstance(target, dict):
        raise AdapterError("invalid_target", "target must be a mapping")
    engine = target.get("engine")
    if engine not in SUPPORTED_ENGINES:
        raise AdapterError("unsupported_engine", "engine must be one of " + ",".join(SUPPORTED_ENGINES))
    host = target.get("host")
    if not isinstance(host, str) or not _valid_host(host.strip()):
        raise AdapterError("invalid_target", "host must be a DNS name or IP address")
    host = host.strip()
    port = target.get("port", DEFAULT_PORTS[engine])
    if type(port) is not int or not 1 <= port <= 65535:
        raise AdapterError("invalid_target", "port must be an integer 1..65535")
    database = target.get("database", "")
    if not isinstance(database, str) or len(database) > 128:
        raise AdapterError("invalid_target", "database must be a string up to 128 characters")
    if any(ord(ch) < 32 or ch in ';{}"' for ch in database):
        raise AdapterError("invalid_target", "database contains forbidden characters")
    if engine != "redis" and not database:
        raise AdapterError("invalid_target", f"database is required for {engine}")
    if engine == "oracle" and not _ORACLE_SERVICE_RE.match(database):
        # '(' ')' '=' 공백 등 DSN 구분자가 섞인 서비스명은 접속 설명자 조작 수단이 된다.
        raise AdapterError("invalid_target", "oracle service name has an invalid format")
    timeout = target.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if type(timeout) is not int or not MIN_TIMEOUT_SECONDS <= timeout <= MAX_TIMEOUT_SECONDS:
        raise AdapterError("invalid_target",
                           f"timeout_seconds must be an integer {MIN_TIMEOUT_SECONDS}..{MAX_TIMEOUT_SECONDS}")
    tls = target.get("tls", {})
    if not isinstance(tls, dict) or set(tls) - {"ca_file"}:
        # TLS 를 끄는 설정은 존재하지 않는다. 알 수 없는 키는 조용히 무시하지 않는다.
        raise AdapterError("invalid_tls", "tls supports only an optional ca_file; TLS cannot be disabled")
    ca_file = tls.get("ca_file")
    if ca_file is not None:
        if not isinstance(ca_file, str) or not ca_file.startswith("/") or len(ca_file) > 256:
            raise AdapterError("invalid_tls", "tls.ca_file must be an absolute path")
        if any(ord(ch) < 32 or ch in ';{}"' for ch in ca_file):
            raise AdapterError("invalid_tls", "tls.ca_file contains forbidden characters")
        if not os.path.isfile(ca_file):
            # 지정된 CA 가 없으면 시스템 신뢰 저장소로 조용히 내려가지 않는다(fail-closed).
            raise AdapterError("tls_ca_missing", "tls.ca_file is not present in the container")
        if engine == "sqlserver":
            # msodbcsql18 은 OS 신뢰 저장소로만 체인을 검증한다. 파일 경로를 받아들이면
            # '마운트한 CA 가 적용됐다'는 거짓 보증이 된다 → 설정 자체를 거부한다.
            raise AdapterError("invalid_tls",
                               "sqlserver verifies with the image trust store; install the CA at build time "
                               "instead of tls.ca_file")
    driver = target.get("odbc_driver", DEFAULT_ODBC_DRIVER)
    if not isinstance(driver, str) or not re.fullmatch(r"[A-Za-z0-9 ._+-]{1,64}", driver):
        raise AdapterError("invalid_target", "odbc_driver has an invalid format")
    return _Target(engine, host, port, database, timeout, ca_file, driver)


def _credentials(credentials: Any, *, required: bool) -> tuple[str, str]:
    if not isinstance(credentials, dict):
        raise AdapterError("invalid_credentials", "credentials must be a mapping")
    username = credentials.get("username", "")
    password = credentials.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str):
        raise AdapterError("invalid_credentials", "username/password must be strings")
    # 비밀값을 가공하지 않는다: 개행/공백도 유효 문자일 수 있으므로 cli 가 읽은 바이트를
    # 그대로 전달한다(조용한 정규화 금지). 사용자명만 형식을 검사하고 역시 고치지 않는다.
    if username and (username != username.strip() or any(ord(ch) < 32 for ch in username)):
        raise AdapterError("invalid_credentials",
                           "username must not contain control characters or surrounding whitespace")
    if required and (not username or not password):
        raise AdapterError("invalid_credentials", "username and password are required")
    return username, password


def _number(value: Any, name: str) -> float:
    """유한하고 음수가 아닌 숫자만 통과시킨다(runtime.decorate 와 동일 기준)."""
    if value is None or isinstance(value, bool):
        raise AdapterError("invalid_metric", f"{name} is not numeric")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise AdapterError("invalid_metric", f"{name} is not numeric") from None
    if not math.isfinite(number):
        raise AdapterError("invalid_metric", f"{name} is not finite")
    if number < 0:
        raise AdapterError("invalid_metric", f"{name} is negative")
    return number


def _format(number: float) -> str:
    if float(number).is_integer() and abs(number) < 1e15:
        return str(int(number))
    return f"{number:.6g}"


def _one_row(cursor, columns: int) -> tuple:
    """1행만 기대한다. 2행 이상은 고정 질의 계약 위반이므로 truncated 로 끊는다."""
    rows = cursor.fetchmany(2)
    if rows is None:
        rows = []
    rows = list(rows)
    if len(rows) > 1:
        raise AdapterError("truncated", f"fixed aggregate query returned more than 1 row (cap {MAX_ROWS})")
    if not rows:
        raise AdapterError("catalog_unavailable", "fixed aggregate query returned no row")
    row = tuple(rows[0])
    if len(row) != columns:
        raise AdapterError("catalog_unavailable", f"expected {columns} aggregate columns")
    return row


def _close(resource) -> None:
    try:
        resource.close()
    except Exception:
        pass


def _rollback(connection) -> None:
    try:
        connection.rollback()
    except Exception:
        pass


def _finish(connection) -> None:
    """성공·실패 모두 같은 순서로 정리한다: rollback → close."""
    _rollback(connection)
    _close(connection)


# ─────────────────────────────────────────────────────────────────────────────
# 엔진별 수집기
# ─────────────────────────────────────────────────────────────────────────────
def _collect_mysql(cfg: _Target, credentials: Any) -> list[Sample]:
    pymysql = _import("pymysql")
    username, password = _credentials(credentials, required=True)
    # pymysql 의 ssl dict 는 ca 가 없으면 verify_mode 를 CERT_NONE 으로 만든다.
    # 직접 만든 SSLContext 를 넘겨 CA 유무와 무관하게 검증을 강제한다.
    context = _tls_context(cfg.ca_file)
    kwargs = dict(
        host=cfg.host, port=cfg.port, user=username, password=password,
        database="information_schema",
        connect_timeout=cfg.connect_timeout, read_timeout=cfg.timeout, write_timeout=cfg.timeout,
        charset="utf8mb4", autocommit=True, ssl=context,
    )
    try:
        connection = pymysql.connect(**kwargs)
    except Exception as exc:
        raise _fail(exc, "mysql connect") from None
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SET SESSION TRANSACTION READ ONLY")
            # read_timeout 은 소켓만 끊는다. 서버 측 취소는 MAX_EXECUTION_TIME 이 담당한다.
            # bound client-side by pymysql: an int renders as the same literal text as before
            cursor.execute("SET SESSION MAX_EXECUTION_TIME=%s", (int(cfg.timeout * 1000),))
            cursor.execute(MYSQL_SQL, (cfg.database,))
            allocated, data, index, tables = _one_row(cursor, 4)
        finally:
            _close(cursor)
    except Exception as exc:
        raise _fail(exc, "mysql collect") from None
    finally:
        _finish(connection)
    return [
        Sample("dbops_daily_mysql_schema_allocated_bytes", _number(allocated, "mysql allocated bytes")),
        Sample("dbops_daily_mysql_schema_data_bytes", _number(data, "mysql data bytes")),
        Sample("dbops_daily_mysql_schema_index_bytes", _number(index, "mysql index bytes")),
        Sample("dbops_daily_mysql_schema_table_count", _number(tables, "mysql table count")),
    ]


def _collect_postgresql(cfg: _Target, credentials: Any) -> list[Sample]:
    psycopg2 = _import("psycopg2")
    username, password = _credentials(credentials, required=True)
    # sslrootcert 를 비우면 libpq 는 ~/.postgresql/root.crt 를 찾는다(비루트 홈에는 없다).
    # 검증 경로를 추측에 맡기지 않도록 CA 경로를 항상 명시한다.
    kwargs = dict(
        host=cfg.host, port=cfg.port, dbname=cfg.database, user=username, password=password,
        connect_timeout=cfg.connect_timeout,
        sslmode="verify-full",
        # libpq>=16 의 특수값 'system' = OS 신뢰 저장소(핀된 psycopg2-binary 2.9.13 은 libpq 18.4).
        # 빈 값으로 두면 ~/.postgresql/root.crt 를 찾으므로 항상 명시한다.
        sslrootcert=cfg.ca_file or "system",
        options=f"-c statement_timeout={cfg.timeout * 1000} -c default_transaction_read_only=on",
    )
    try:
        connection = psycopg2.connect(**kwargs)
    except Exception as exc:
        raise _fail(exc, "postgresql connect") from None
    try:
        connection.set_session(readonly=True)
        cursor = connection.cursor()
        try:
            cursor.execute(POSTGRESQL_SQL)
            size, tables, indexes = _one_row(cursor, 3)
        finally:
            _close(cursor)
    except Exception as exc:
        raise _fail(exc, "postgresql collect") from None
    finally:
        _finish(connection)
    return [
        Sample("dbops_daily_postgresql_database_size_bytes", _number(size, "postgresql database bytes")),
        Sample("dbops_daily_postgresql_user_table_count", _number(tables, "postgresql table count")),
        Sample("dbops_daily_postgresql_user_index_count", _number(indexes, "postgresql index count")),
    ]


def _odbc_quote(value: str) -> str:
    """ODBC 속성값을 중괄호로 감싸고 내부 '}' 를 '}}' 로 이스케이프한다(';' 주입 차단)."""
    return "{" + str(value).replace("}", "}}") + "}"


def _collect_sqlserver(cfg: _Target, credentials: Any) -> list[Sample]:
    pyodbc = _import("pyodbc")
    username, password = _credentials(credentials, required=True)
    try:
        installed = list(pyodbc.drivers())
    except Exception:
        installed = []
    if cfg.odbc_driver not in installed:
        # pyodbc 는 import 되지만 시스템 ODBC 드라이버가 없으면 접속 자체가 불가능하다.
        raise AdapterError("driver_unavailable", "the configured ODBC driver is not installed in this image")
    # 검증은 OS 신뢰 저장소로만 이뤄진다(사설 CA 는 이미지 빌드 시 설치).
    # tls.ca_file 은 _parse_target 에서 이미 거부된다 — 여기서 조용히 무시하지 않는다.
    parts = [
        f"DRIVER={_odbc_quote(cfg.odbc_driver)}",
        f"SERVER={cfg.host},{cfg.port}",
        f"DATABASE={_odbc_quote(cfg.database)}",
        f"UID={_odbc_quote(username)}",
        f"PWD={_odbc_quote(password)}",
        "Encrypt=yes",
        "TrustServerCertificate=no",
        f"Connection Timeout={cfg.connect_timeout}",
        "ApplicationIntent=ReadOnly",
    ]
    try:
        connection = pyodbc.connect(";".join(parts), autocommit=False, readonly=True)
        connection.timeout = cfg.timeout
    except Exception as exc:
        raise _fail(exc, "sqlserver connect") from None
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(SQLSERVER_SQL)
            allocated, files = _one_row(cursor, 2)
        finally:
            _close(cursor)
    except Exception as exc:
        raise _fail(exc, "sqlserver collect") from None
    finally:
        _finish(connection)
    return [
        Sample("dbops_daily_sqlserver_database_allocated_bytes", _number(allocated, "sqlserver allocated bytes")),
        Sample("dbops_daily_sqlserver_database_file_count", _number(files, "sqlserver file count")),
    ]


def _collect_oracle(cfg: _Target, credentials: Any) -> list[Sample]:
    oracledb = _import("oracledb")
    username, password = _credentials(credentials, required=True)
    # 접속 설명자를 문자열로 조립하지 않는다(괄호/'=' 주입 경로 제거).
    # 타입이 지정된 파라미터로만 host/port/service_name/protocol 을 전달한다.
    kwargs: dict[str, Any] = dict(
        user=username, password=password,
        host=cfg.host, port=cfg.port, service_name=cfg.database,
        protocol="tcps", ssl_server_dn_match=True,
        ssl_context=_tls_context(cfg.ca_file),
        tcp_connect_timeout=cfg.connect_timeout,
    )
    try:
        connection = oracledb.connect(**kwargs)
        connection.call_timeout = cfg.timeout * 1000
    except Exception as exc:
        raise _fail(exc, "oracle connect") from None
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(ORACLE_SQL)
            total, segments = _one_row(cursor, 2)
        finally:
            _close(cursor)
    except Exception as exc:
        raise _fail(exc, "oracle collect") from None
    finally:
        _finish(connection)
    return [
        Sample("dbops_daily_oracle_user_segment_bytes", _number(total, "oracle segment bytes")),
        Sample("dbops_daily_oracle_user_segment_count", _number(segments, "oracle segment count")),
    ]


_REDIS_MEMORY = (
    ("dbops_daily_redis_used_memory_bytes", "used_memory", True),
    ("dbops_daily_redis_used_memory_rss_bytes", "used_memory_rss", False),
    ("dbops_daily_redis_used_memory_peak_bytes", "used_memory_peak", False),
    ("dbops_daily_redis_maxmemory_bytes", "maxmemory", False),
    ("dbops_daily_redis_mem_fragmentation_ratio", "mem_fragmentation_ratio", False),
)
_REDIS_PERSISTENCE = (
    ("dbops_daily_redis_rdb_changes_since_last_save", "rdb_changes_since_last_save", False),
    ("dbops_daily_redis_rdb_last_save_timestamp_seconds", "rdb_last_save_time", False),
    ("dbops_daily_redis_rdb_bgsave_in_progress", "rdb_bgsave_in_progress", False),
    ("dbops_daily_redis_aof_enabled", "aof_enabled", False),
    ("dbops_daily_redis_aof_rewrite_in_progress", "aof_rewrite_in_progress", False),
    ("dbops_daily_redis_loading", "loading", False),
)


def _collect_redis(cfg: _Target, credentials: Any) -> list[Sample]:
    """INFO memory/persistence 만 읽는다. KEYS/SCAN 등 키 공간 탐색은 하지 않는다."""
    redis = _import("redis")
    username, password = _credentials(credentials, required=False)
    kwargs: dict[str, Any] = dict(
        host=cfg.host, port=cfg.port, socket_timeout=cfg.timeout,
        socket_connect_timeout=cfg.connect_timeout, decode_responses=True,
        ssl=True, ssl_cert_reqs="required", ssl_check_hostname=True,
    )
    if cfg.ca_file:
        # 미지정이면 redis-py 가 ssl.create_default_context() 로 시스템 루트를 적용한다.
        kwargs["ssl_ca_certs"] = cfg.ca_file
    if username:
        kwargs["username"] = username
    if password:
        kwargs["password"] = password
    try:
        client = redis.Redis(**kwargs)
    except Exception as exc:
        raise _fail(exc, "redis client") from None
    try:
        memory = client.info("memory")
        persistence = client.info("persistence")
    except Exception as exc:
        raise _fail(exc, "redis collect") from None
    finally:
        _close(client)
    if not isinstance(memory, dict) or not isinstance(persistence, dict):
        raise AdapterError("catalog_unavailable", "redis INFO did not return a mapping")
    samples: list[Sample] = []
    for name, key, required in _REDIS_MEMORY:
        if key in memory:
            samples.append(Sample(name, _number(memory[key], name)))
        elif required:
            raise AdapterError("catalog_unavailable", "redis INFO memory lacks used_memory")
    for name, key, _required in _REDIS_PERSISTENCE:
        if key in persistence:
            samples.append(Sample(name, _number(persistence[key], name)))
    status = persistence.get("rdb_last_bgsave_status")
    if isinstance(status, str):
        samples.append(Sample("dbops_daily_redis_rdb_last_bgsave_ok", 1.0 if status.lower() == "ok" else 0.0))
    if not samples:
        raise AdapterError("catalog_unavailable", "redis INFO returned no usable field")
    return samples


_COLLECTORS = {
    "mysql": _collect_mysql,
    "postgresql": _collect_postgresql,
    "sqlserver": _collect_sqlserver,
    "oracle": _collect_oracle,
    "redis": _collect_redis,
}


# ─────────────────────────────────────────────────────────────────────────────
# 공개 API
# ─────────────────────────────────────────────────────────────────────────────
def collect_samples(target: dict, credentials: dict) -> list[Sample]:
    cfg = _parse_target(target)
    samples = _COLLECTORS[cfg.engine](cfg, credentials)
    known = set(metric_names(cfg.engine))
    seen: set[str] = set()
    for sample in samples:
        if sample.name not in known or sample.name in seen:
            raise AdapterError("invalid_metric", "metric name is unknown or duplicated")
        seen.add(sample.name)
    if not samples or len(samples) > MAX_METRICS:
        raise AdapterError("invalid_metric", f"sample count must be 1..{MAX_METRICS}")
    return samples


def render(samples: list[Sample]) -> str:
    """``dbops_daily_<이름> <숫자>`` 스칼라 줄만 만든다(라벨·HELP·TYPE 없음)."""
    lines = []
    for sample in samples:
        if not re.fullmatch(r"dbops_daily_[a-zA-Z0-9_]+", sample.name):
            raise AdapterError("invalid_metric", "metric name must match dbops_daily_[a-zA-Z0-9_]+")
        lines.append(f"{sample.name} {_format(_number(sample.value, sample.name))}")
    return "\n".join(lines) + "\n"


def collect(target: dict, credentials: dict) -> str:
    """하루 1회 요약 스냅샷을 Prometheus 스칼라 텍스트로 돌려준다.

    대상 식별 라벨은 붙이지 않는다(runtime 이 붙인다). 실패는 자격증명·SQL·드라이버
    원문을 담지 않는 :class:`AdapterError` 로만 보고된다.
    """
    try:
        return render(collect_samples(target, credentials))
    except AdapterError:
        raise
    except Exception as exc:
        raise AdapterError(classify(exc), "daily collect") from None
