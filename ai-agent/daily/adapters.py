"""Daily 수집용 실 접속 어댑터 (읽기 전용, 경계 고정).

설계 계약
- 드라이버는 **엔진별 지연 import**. 이미지에 없는 드라이버는 수집 시작 시
  ``driver_unavailable`` 분류로 fail-closed 되며 다른 엔진 수집을 막지 않는다.
- TLS 는 기본 필수(fail-closed). 검증 가능한 CA 번들이 없으면 접속하지 않는다.
  Workshop 등 평문 환경은 ``options.tls_required: false`` 를 **명시**해야 한다.
- 모든 조회는 카탈로그 전용 SELECT/SHOW 이며 행 수 상한을 강제한다. 서버 측 취소 수단은
  엔진별로 다르다: PostgreSQL ``statement_timeout``, SQL Server ODBC query timeout,
  Oracle ``call_timeout``, MySQL ``MAX_EXECUTION_TIME``(SELECT 한정; SHOW 는 소켓
  read_timeout 과 capture deadline 으로만 제한), Valkey/ElastiCache 는 소켓 타임아웃만 가능.
  collectors 의 capture deadline 은 **하드 상한이 아니다**: 만료 후 새 호출/새 페이지를
  시작하지 않는 협조적 마감시한이며, 이미 전송된 호출은 위 엔진별 타임아웃으로만 끊긴다.
  **capture 1회 전체 소요에 대해 증명된 상한은 없다**: DNS 해석, TCP/TLS 연결, 소켓 read 와
  재시도(``retries={"max_attempts": 2}``), 쿼리마다 반복되는 타임아웃이 누적될 수 있다.
  상한이 필요하면 프로세스/스케줄러 수준의 외부 타임아웃으로 강제해야 한다.
- 예외 메시지에는 드라이버 원문/DSN/비밀값을 담지 않는다. :func:`classify` 가 만든
  안정적인 분류 문자열만 노출한다(core 스레드 보안 요구).
- 파일을 쓰지 않는다. 스냅샷은 메모리로만 반환한다.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 600
CONNECT_TIMEOUT_CAP_SECONDS = 15


class AdapterError(RuntimeError):
    """접속/조회 실패. ``code`` 는 안정적인 분류, ``detail`` 은 비밀값 없는 보조 설명."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

    def classification(self) -> str:
        return f"{self.code}: {self.detail}" if self.detail else self.code


class RowLimitExceeded(AdapterError):
    """행 수 상한 초과 — truncation 이므로 해당 스코프는 incomplete 로 남긴다."""

    def __init__(self, max_rows: int):
        super().__init__("truncated", f"row limit {max_rows} exceeded")


# [FullScan3x B2-D24] 맨 숫자 코드(229/297/208/1146/2003)는 '1229' 같은 더 긴 숫자에 부분 매칭돼 오분류됐다.
#   숫자 코드는 접두 문맥(ORA-/SQLSTATE/Error/MySQL '(1045)' 등 경계)을 요구한다. \b 로 토큰 경계도 강제.
_NUMCTX = r"(?:ORA-|SQLSTATE[ ]?|Error[ ]?|HY|\(|\b)"
_AUTH_RE = re.compile(r"auth|password|login failed|28000|28P01|ORA-01017|ORA-01005|" + _NUMCTX + r"(?:1045|18456)\b|WRONGPASS|NOAUTH", re.I)
_PERM_RE = re.compile(r"permission|denied|privilege|insufficient|42501|ORA-00942|ORA-01031|" + _NUMCTX + r"(?:1142|1143|229|297)\b|NOPERM", re.I)
_TIMEOUT_RE = re.compile(r"timeout|timed out|HYT00|HYT01|57014|ORA-01013", re.I)
_TLS_RE = re.compile(r"ssl|tls|certificate|verify failed", re.I)
_NET_RE = re.compile(r"could not connect|connection refused|no route|getaddrinfo|name or service|ORA-12541|ORA-12170|08001|08S01|" + _NUMCTX + r"2003\b", re.I)
_OBJECT_RE = re.compile(r"does not exist|unknown column|invalid identifier|invalid column|ORA-00904|ORA-00942|42S02|42703|" + _NUMCTX + r"(?:1146|208)\b", re.I)


def classify(exc: BaseException) -> str:
    """드라이버 예외를 비밀값 없는 안정 분류로 축약한다.

    원문에는 DSN/사용자명/행 데이터가 섞일 수 있으므로 절대 그대로 쓰지 않는다.
    """
    if isinstance(exc, AdapterError):
        return exc.classification()
    text = f"{type(exc).__name__} {exc}"
    # [FullScan3x B2-D24] 평가 순서: timeout → auth → permission → tls → object → net.
    #   (TLS 연결 중 timeout 이 tls_error 로 분류되던 순서 문제 교정 — timeout 을 먼저 본다.)
    if _TIMEOUT_RE.search(text):
        return "timeout"
    if _AUTH_RE.search(text):
        return "auth_failed"
    if _PERM_RE.search(text):
        return "permission_denied"
    if _TLS_RE.search(text):
        return "tls_error"
    if _OBJECT_RE.search(text):
        return "catalog_unavailable: expected dictionary view or column missing"
    if _NET_RE.search(text):
        return "connect_failed"
    return f"driver_error: {type(exc).__name__}"


# ─────────────────────────────────────────────────────────────────────────────
# 접속 재료 (Secrets Manager 참조 + 명시 엔드포인트)
# ─────────────────────────────────────────────────────────────────────────────
def resolve_timeout(target: dict) -> int:
    value = target.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > MAX_TIMEOUT_SECONDS:
        raise AdapterError("invalid_target", "timeout_seconds must be 1..600")
    return value


def _odbc_quote(value: str) -> str:
    """[FullScan3x B2-D12] ODBC 연결 문자열 값을 중괄호로 감싸고 내부 '}' 를 '}}' 로 이스케이프한다.

    f"PWD={secret['password']}" 를 ';'.join 하면 비밀번호에 ';' 가 들어갈 때 뒤 속성을 주입/덮어쓸 수 있다
    (예: 'p;TrustServerCertificate=yes' 로 TLS 검증 무력화). 모든 값을 {..} 로 감싸 구분자 해석을 차단한다.
    """
    return "{" + str(value).replace("}", "}}") + "}"


def _secret(target: dict, username_optional: bool = False) -> dict:
    """installer/scripts/secret-password.py 와 같은 규칙으로 Secret 을 해석한다.

    JSON 객체면 password 가 필수이고 username 은 Secret 값이 우선, 없으면 노드 username 을 쓴다.
    평문이나 객체가 아닌 JSON 은 원문 전체가 비밀번호이며 username 은 노드 값을 쓴다.
    username 은 SQL 엔진에 필수다. username_optional(Valkey) 이면 어디에도 없을 때 빈 값으로 돌려주고
    호출자는 password 만으로 AUTH 한다(default 사용자, ElastiCache AUTH 토큰·requirepass 평문 Secret).
    host/port/dbname 같은 접속 보조 값은 JSON 객체일 때만 돌려준다. 오류에는 비밀값을 넣지 않는다.
    """
    secret_id = target.get("secret_id")
    if not isinstance(secret_id, str) or not secret_id.strip():
        raise AdapterError("invalid_target", "secret_id is required for this engine")
    node_user = target.get("username")
    node_user = node_user.strip() if isinstance(node_user, str) else ""
    try:
        import boto3
    except ImportError:
        raise AdapterError("driver_unavailable", "boto3 is not installed") from None
    try:
        client = boto3.client("secretsmanager", region_name=target.get("region") or None)
        payload = client.get_secret_value(SecretId=secret_id)["SecretString"]
    except Exception as exc:  # 비밀값이 섞일 수 있어 원문을 전파하지 않는다
        raise AdapterError("secret_unavailable", type(exc).__name__) from None
    if not isinstance(payload, str) or not payload:
        raise AdapterError("secret_invalid", "SecretString is empty")
    try:
        data = json.loads(payload)
    except ValueError:
        data = None
    if isinstance(data, dict):
        password = data.get("password")
        if not isinstance(password, str) or not password:
            raise AdapterError("secret_invalid", "JSON secret needs a non-empty string password")
        username = data.get("username")
        if username is not None and not isinstance(username, str):
            raise AdapterError("secret_invalid", "JSON secret username must be a string")
        username = (username or "").strip() or node_user
        if not username and not username_optional:
            raise AdapterError("secret_invalid", "username missing in secret and node")
        return {**data, "username": username, "password": password}
    if not node_user and not username_optional:
        raise AdapterError("secret_invalid", "a plain-text secret needs the node username")
    return {"username": node_user, "password": payload}


# [FullScan3x F4(강화)] DNS 라벨 단위 검증: 각 라벨 1~63자, 영숫자로 시작·끝, 내부에만 하이픈/밑줄 허용.
#   (과거 `^[A-Za-z0-9._\-]+$` 는 '...', 'foo..example'(빈 라벨), 선행/후행 점도 통과해 주석의 'DNS 형식'
#    주장보다 약했다. 이 문자열들 자체가 주입은 아니나, 형식 보증을 주석과 일치시킨다.)
_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?$")


def _valid_host(host: str) -> bool:
    """[FullScan3x F4] ODBC SERVER 로 들어갈 host 를 엄격히 제한한다. ';', '}', 개행, 공백 등 ODBC
    구분자/제어문자가 섞이면 연결 속성 주입이 가능하므로 DNS명/IPv4 형태(또는 대괄호 IPv6)만 허용."""
    if not host or len(host) > 253:
        return False
    if host.startswith("[") and host.endswith("]"):  # IPv6 리터럴
        inner = host[1:-1]
        if not inner:
            return False
        try:
            import ipaddress
            ipaddress.ip_address(inner)   # IPv6(또는 IPv4) 정확 검증 — '[:::]' 같은 형식 거부
            return True
        except ValueError:
            return False
    # DNS 이름/IPv4: 점으로 분할해 라벨 단위 검증(빈 라벨·연속점·선행/후행 점 거부).
    labels = host.split(".")
    if any(lbl == "" for lbl in labels):
        return False
    return all(_LABEL_RE.match(lbl) for lbl in labels)


def _endpoint(target: dict, secret: dict, default_port: int) -> tuple[str, int]:
    """엔드포인트는 명시 target 값이 우선이고, secret host 와 다르면 접속하지 않는다."""
    ep = target.get("endpoint") or {}
    host = (ep.get("host") or "").strip() or (secret.get("host") or "").strip()
    if not host:
        raise AdapterError("invalid_target", "endpoint host is unknown")
    # [FullScan3x F4] host 형식 엄격 검증 — ODBC/DSN 구분자 주입 차단(SERVER 값은 이스케이프 전 연결됨).
    if not _valid_host(host):
        raise AdapterError("invalid_target", "endpoint host has an invalid format")
    secret_host = (secret.get("host") or "").strip().lower()
    if ep.get("host") and secret_host and secret_host != host.lower():
        raise AdapterError("endpoint_mismatch", "target endpoint differs from secret host")
    port = ep.get("port") or secret.get("port") or default_port
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise AdapterError("invalid_target", "endpoint port is not an integer") from None
    if not (1 <= port <= 65535):
        raise AdapterError("invalid_target", "endpoint port out of range (1..65535)")
    return host, port


RDS_CA_BUNDLE = "/etc/dbops/tls/rds-global-bundle.pem"
SYSTEM_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
# 이미지(ai-agent/daily/Dockerfile)가 RDS 전역 번들을 넣고 같은 인증서를 OS 신뢰 저장소에도 등록한다.
# ElastiCache 는 공개 CA(Amazon Trust Services) 인증서라 OS 번들로 검증된다.
AUTO_CA_BUNDLES = ((".rds.amazonaws.com", RDS_CA_BUNDLE), (".cache.amazonaws.com", SYSTEM_CA_BUNDLE))


def _auto_ca(host: str) -> str | None:
    name = (host or "").strip().lower().rstrip(".")
    for suffix, path in AUTO_CA_BUNDLES:
        if name.endswith(suffix):
            return path
    return None


def _tls(options: dict, engine: str, host: str = "") -> dict:
    """TLS 설정을 fail-closed 로 정리한다.

    tls_ca_bundle 이 비어 있으면 AWS 관리형 엔드포인트(host)에 한해 이미지 안의 번들을 고른다.
    그 밖의 host 이거나 고른 파일이 없으면 접속하지 않는다.
    """
    required = options.get("tls_required", True)
    if not isinstance(required, bool):
        raise AdapterError("invalid_option", "tls_required must be boolean")
    ca = options.get("tls_ca_bundle")
    ca = ca.strip() if isinstance(ca, str) else ""
    auto = False
    if required and not ca:
        ca = _auto_ca(host) or ""
        if not ca:
            raise AdapterError("tls_ca_missing",
                               f"{engine} requires options.tls_ca_bundle while tls_required is true")
        if not os.path.isfile(ca):
            raise AdapterError("tls_ca_missing", f"{engine} automatic CA bundle {ca} is not in this image")
        auto = True
    return {"required": required, "ca": ca or None, "auto": auto}


# ─────────────────────────────────────────────────────────────────────────────
# SQL 어댑터
# ─────────────────────────────────────────────────────────────────────────────
class SqlAdapter:
    """``rows()`` 하나만 노출하는 읽기 전용 커서 래퍼."""

    engine = ""

    def __init__(self, timeout_seconds: int):
        self.timeout_seconds = timeout_seconds

    def rows(self, sql: str, params: Any = None, *, database: str | None = None,
             max_rows: int = 20000) -> list[dict]:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    @staticmethod
    def _fetch(cursor, max_rows: int) -> list[dict]:
        fetched = cursor.fetchmany(max_rows + 1)
        if fetched is None:
            fetched = []
        if len(fetched) > max_rows:
            raise RowLimitExceeded(max_rows)
        columns = [d[0].lower() for d in (cursor.description or [])]
        out = []
        for row in fetched:
            if isinstance(row, dict):
                out.append({k.lower(): v for k, v in row.items()})
            else:
                out.append(dict(zip(columns, row)))
        return out


class MySqlAdapter(SqlAdapter):
    engine = "mysql"

    def __init__(self, target: dict, options: dict):
        super().__init__(resolve_timeout(target))
        try:
            import pymysql
        except ImportError:
            raise AdapterError("driver_unavailable", "pymysql is not installed") from None
        secret = _secret(target)
        host, port = _endpoint(target, secret, 3306)
        tls = _tls(options, "mysql", host)
        kwargs = dict(
            host=host, port=port, user=secret["username"], password=secret["password"],
            database=secret.get("dbname") or "information_schema",
            connect_timeout=min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout_seconds),
            read_timeout=self.timeout_seconds, write_timeout=self.timeout_seconds,
            charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor, autocommit=True,
            # read_timeout 은 클라이언트 소켓만 끊고 서버 쿼리를 취소하지 않는다.
            # MAX_EXECUTION_TIME 으로 SELECT 를 서버 측에서 중단시킨다(SHOW 문에는 적용되지 않으므로
            # SHOW 계열은 read_timeout + capture deadline 으로만 제한된다).
            init_command=f"SET SESSION MAX_EXECUTION_TIME={self.timeout_seconds * 1000}",
        )
        if tls["required"]:
            kwargs["ssl"] = {"ca": tls["ca"], "check_hostname": True}
        try:
            self._conn = pymysql.connect(**kwargs)
        except Exception as exc:
            raise AdapterError(classify(exc), "mysql connect") from None

    def rows(self, sql, params=None, *, database=None, max_rows=20000):
        with self._conn.cursor() as cur:
            cur.execute(sql, params or None)
            return self._fetch(cur, max_rows)

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


class PostgresAdapter(SqlAdapter):
    """pg 카탈로그는 데이터베이스마다 다르므로 명시된 DB 별로 연결을 만든다."""

    engine = "postgresql"

    def __init__(self, target: dict, options: dict):
        super().__init__(resolve_timeout(target))
        try:
            import psycopg2
            import psycopg2.extras
        except ImportError:
            raise AdapterError("driver_unavailable", "psycopg2 is not installed") from None
        self._psycopg2 = psycopg2
        self._secret = _secret(target)
        self._host, self._port = _endpoint(target, self._secret, 5432)
        self._tls = _tls(options, "postgresql", self._host)
        self._default_db = options.get("parameters_database") or self._secret.get("dbname") or "postgres"
        self._conns: dict[str, Any] = {}
        self._connect(self._default_db)

    def _connect(self, database: str):
        # [FullScan3x B2-D17] DB별 커넥션을 capture 종료까지 쌓아두면 max_databases(최대 500)만큼
        #   유휴 세션이 유지돼 Aurora/RDS max_connections 를 잠식한다. 수집은 DB별 순차 진행이므로
        #   '현재 DB + 기본 DB' 만 유지(LRU 1~2)하고, 그 외 캐시 연결은 닫는다. 끊긴 연결은 재생성.
        cached = self._conns.get(database)
        if cached is not None:
            if getattr(cached, "closed", 0):
                self._conns.pop(database, None)  # 끊긴 연결 → 아래에서 재연결
            else:
                return cached
        # 현재/기본 DB 를 제외한 다른 캐시 연결을 닫아 유휴 세션 누적을 막는다.
        for db in [d for d in self._conns if d not in (database, self._default_db)]:
            try:
                self._conns.pop(db).close()
            except Exception:
                pass
        kwargs = dict(
            host=self._host, port=self._port, dbname=database,
            user=self._secret["username"], password=self._secret["password"],
            connect_timeout=min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout_seconds),
            options=f"-c statement_timeout={self.timeout_seconds * 1000}",
        )
        if self._tls["required"]:
            kwargs["sslmode"] = "verify-full"
            kwargs["sslrootcert"] = self._tls["ca"]
        else:
            kwargs["sslmode"] = "prefer"
        try:
            conn = self._psycopg2.connect(**kwargs)
            conn.set_session(readonly=True, autocommit=True)
        except Exception as exc:
            raise AdapterError(classify(exc), "postgresql connect") from None
        self._conns[database] = conn
        return conn

    def rows(self, sql, params=None, *, database=None, max_rows=20000):
        conn = self._connect(database or self._default_db)
        with conn.cursor(cursor_factory=self._psycopg2.extras.RealDictCursor) as cur:
            if params:
                cur.execute(sql, params)
            else:
                cur.execute(sql)
            return self._fetch(cur, max_rows)

    def close(self):
        for conn in self._conns.values():
            try:
                conn.close()
            except Exception:
                pass
        self._conns.clear()


class SqlServerAdapter(SqlAdapter):
    engine = "sqlserver"

    def __init__(self, target: dict, options: dict):
        super().__init__(resolve_timeout(target))
        try:
            import pyodbc
        except ImportError:
            raise AdapterError("driver_unavailable", "pyodbc is not installed") from None
        driver = options.get("odbc_driver") or "ODBC Driver 18 for SQL Server"
        # pyodbc 는 wheel 로 import 되지만 ODBC 드라이버(msodbcsql18)는 시스템 패키지다.
        # 없으면 조용히 건너뛰지 않고 fail-closed 한다.
        try:
            installed = list(pyodbc.drivers())
        except Exception:  # noqa: BLE001
            installed = []
        if driver not in installed:
            raise AdapterError("driver_unavailable",
                               f"ODBC driver '{driver}' is not installed in this image")
        secret = _secret(target)
        host, port = _endpoint(target, secret, 1433)
        tls = _tls(options, "sqlserver", host)
        parts = [
            f"DRIVER={{{driver}}}", f"SERVER={host},{port}",
            # [FullScan3x B2-D12] 값은 _odbc_quote 로 감싸 ';' 속성 주입을 차단한다.
            f"DATABASE={_odbc_quote(secret.get('dbname') or 'master')}",
            f"UID={_odbc_quote(secret['username'])}", f"PWD={_odbc_quote(secret['password'])}",
            f"Encrypt={'yes' if tls['required'] else 'no'}",
            f"TrustServerCertificate={'no' if tls['required'] else 'yes'}",
            f"Connection Timeout={min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout_seconds)}",
            "ApplicationIntent=ReadOnly",
        ]
        # [FullScan3x F4] CA 번들을 ServerCertificate 로 넣지 않는다. msodbcsql18 의 ServerCertificate 는
        #   'strict(Encrypt=strict, TDS 8.0)에서 서버가 제시한 인증서 파일과의 정확한 일치(파일 고정)'이지
        #   일반 CA 체인/만료/호스트명 검증이 아니며 CA 번들과 동등하지 않다. 사설 CA 는 OS/컨테이너 trust store 에
        #   신뢰 루트를 설치하고 Encrypt=yes;TrustServerCertificate=no(위에서 설정) 로 체인·호스트명을 검증한다.
        #   즉 tls_ca_bundle 은 '컨테이너 trust store 에 설치되어야 함'을 뜻하는 운영 전제이며, 여기서 조용히
        #   insecure 로 바꾸거나 CA 를 무시하지 않는다. (인증서 고정이 필요하면 별도 옵션 tls_server_certificate
        #   + Encrypt=strict 를 도입하되 Driver 18.1+/TDS 8.0 지원과 인증서 회전 정책을 먼저 검토할 것.)
        if tls["required"] and not tls["ca"]:
            # tls_required=true 인데 CA 번들 경로 미지정이면 trust store 전제를 세울 수 없다 → 명시적 실패.
            raise AdapterError("tls_ca_missing", "sqlserver tls requires tls_ca_bundle installed in the trust store")
        try:
            self._conn = pyodbc.connect(";".join(parts), autocommit=True, readonly=True)
            self._conn.timeout = self.timeout_seconds
        except Exception as exc:
            raise AdapterError(classify(exc), "sqlserver connect") from None

    def rows(self, sql, params=None, *, database=None, max_rows=20000):
        cur = self._conn.cursor()
        try:
            cur.execute(sql, tuple(params or ()))
            return self._fetch(cur, max_rows)
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


class OracleAdapter(SqlAdapter):
    engine = "oracle"

    def __init__(self, target: dict, options: dict):
        super().__init__(resolve_timeout(target))
        try:
            import oracledb
        except ImportError:
            raise AdapterError("driver_unavailable", "oracledb is not installed") from None
        secret = _secret(target)
        host, port = _endpoint(target, secret, 1521)
        tls = _tls(options, "oracle", host)
        service = options.get("service_name") or secret.get("service_name") or secret.get("dbname")
        if not service:
            raise AdapterError("invalid_option", "options.service_name is required for oracle")
        protocol = "tcps" if tls["required"] else "tcp"
        dsn = (f"(DESCRIPTION=(ADDRESS=(PROTOCOL={protocol})(HOST={host})(PORT={port}))"
               f"(CONNECT_DATA=(SERVICE_NAME={service}))")
        dsn += "(SECURITY=(SSL_SERVER_DN_MATCH=TRUE)))" if tls["required"] else ")"
        kwargs = dict(user=secret["username"], password=secret["password"], dsn=dsn,
                      tcp_connect_timeout=min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout_seconds))
        # 자동으로 고른 RDS 번들은 PEM 파일이라 wallet 디렉터리가 아니다. thin 모드는 OS 신뢰 저장소로
        # 검증하고, 이미지가 같은 인증서를 그 저장소에 넣어 둔다.
        if tls["required"] and tls["ca"] and not tls["auto"]:
            kwargs["wallet_location"] = options.get("wallet_location") or tls["ca"]
        elif tls["required"] and options.get("wallet_location"):
            kwargs["wallet_location"] = options["wallet_location"]
        try:
            self._conn = oracledb.connect(**kwargs)
            self._conn.call_timeout = self.timeout_seconds * 1000
        except Exception as exc:
            raise AdapterError(classify(exc), "oracle connect") from None

    def rows(self, sql, params=None, *, database=None, max_rows=20000):
        cur = self._conn.cursor()
        try:
            cur.arraysize = min(1000, max_rows + 1)
            cur.execute(sql, params or {})
            return self._fetch(cur, max_rows)
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# 비 SQL 어댑터
# ─────────────────────────────────────────────────────────────────────────────
class ValkeyAdapter:
    """Valkey/Redis: CONFIG allowlist + ACL 메타데이터만. 업무 키 스캔 없음."""

    engine = "valkey"

    def __init__(self, target: dict, options: dict):
        self.timeout_seconds = resolve_timeout(target)
        try:
            import redis
        except ImportError:
            raise AdapterError("driver_unavailable", "redis is not installed") from None
        secret = _secret(target, username_optional=True) if target.get("secret_id") else {}
        if secret:
            host, port = _endpoint(target, secret, 6379)
        else:
            ep = target.get("endpoint") or {}
            host, port = (ep.get("host") or "").strip(), int(ep.get("port") or 6379)
            if not host:
                raise AdapterError("invalid_target", "endpoint host is unknown")
        tls = _tls(options, "valkey", host)
        kwargs = dict(host=host, port=port, socket_timeout=self.timeout_seconds,
                      socket_connect_timeout=min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout_seconds),
                      decode_responses=True)
        if secret.get("username"):
            kwargs["username"] = secret["username"]
        if secret.get("password"):
            kwargs["password"] = secret["password"]
        if tls["required"]:
            # [FullScan3x B2-D14] ssl_check_hostname=True 명시 — redis-py 일부 버전 기본값이 False 라
            #   체인만 검증하고 CN/SAN 일치는 확인하지 않아 같은 CA 발급 다른 인증서로 MITM 가능했다.
            #   (MySQL check_hostname=True / PostgreSQL verify-full 과 일관)
            kwargs.update(ssl=True, ssl_cert_reqs="required", ssl_ca_certs=tls["ca"], ssl_check_hostname=True)
        try:
            self._client = redis.Redis(**kwargs)
            self._client.ping()
        except Exception as exc:
            raise AdapterError(classify(exc), "valkey connect") from None

    def config_get(self, pattern: str) -> dict:
        return dict(self._client.config_get(pattern) or {})

    def info(self, section: str) -> dict:
        return dict(self._client.info(section) or {})

    def acl_users(self) -> list:
        return list(self._client.acl_list() or [])

    def acl_getuser(self, username: str) -> dict:
        return dict(self._client.acl_getuser(username) or {})

    def module_list(self) -> list:
        return list(self._client.module_list() or [])

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


class ElastiCacheAdapter:
    """관리형 Valkey(ElastiCache/MemoryDB) 전용 제어평면 어댑터.

    ElastiCache 는 데이터평면에서 ``CONFIG``/``ACL`` 명령을 제한하므로, 적용 중인
    파라미터 값과 RBAC 사용자 메타데이터를 Describe API 로 수집한다. 키 조회 없음.
    """

    engine = "valkey"
    source = "elasticache"

    def __init__(self, target: dict, options: dict):
        self._deadline_check = lambda: None
        self.timeout_seconds = resolve_timeout(target)
        try:
            import boto3
            from botocore.config import Config
        except ImportError:
            raise AdapterError("driver_unavailable", "boto3 is not installed") from None
        self.cache_cluster_id = options.get("elasticache_cluster_id")
        self.replication_group_id = options.get("elasticache_replication_group_id")
        if not (self.cache_cluster_id or self.replication_group_id):
            raise AdapterError("invalid_option",
                               "options.elasticache_cluster_id or elasticache_replication_group_id is required")
        try:
            self._client = boto3.client(
                "elasticache", region_name=target.get("region") or None,
                config=Config(connect_timeout=min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout_seconds),
                              read_timeout=self.timeout_seconds, retries={"max_attempts": 2}),
            )
        except Exception as exc:
            raise AdapterError(classify(exc), "elasticache client") from None

    def set_deadline(self, check) -> None:
        self._deadline_check = check

    def _paginate(self, operation: str, key: str, **kwargs) -> list:
        items: list = []
        paginator = self._client.get_paginator(operation)
        for page in paginator.paginate(**kwargs):
            self._deadline_check()
            items.extend(page.get(key, []))
            if len(items) > 5000:
                raise RowLimitExceeded(5000)
        return items

    def describe_cluster(self) -> dict:
        if self.cache_cluster_id:
            clusters = self._client.describe_cache_clusters(
                CacheClusterId=self.cache_cluster_id).get("CacheClusters", [])
            return clusters[0] if clusters else {}
        groups = self._client.describe_replication_groups(
            ReplicationGroupId=self.replication_group_id).get("ReplicationGroups", [])
        return groups[0] if groups else {}

    def describe_parameters(self, group_name: str) -> list:
        return self._paginate("describe_cache_parameters", "Parameters",
                              CacheParameterGroupName=group_name)

    def describe_users(self) -> list:
        return self._paginate("describe_users", "Users")

    def describe_user_groups(self) -> list:
        return self._paginate("describe_user_groups", "UserGroups")

    def close(self) -> None:
        return None


class DynamoDbAdapter:
    """DynamoDB: Describe/List 제어평면 API 만. Scan/Query/GetItem 없음."""

    engine = "dynamodb"

    def __init__(self, target: dict, options: dict):
        self._deadline_check = lambda: None
        self.timeout_seconds = resolve_timeout(target)
        try:
            import boto3
            from botocore.config import Config
        except ImportError:
            raise AdapterError("driver_unavailable", "boto3 is not installed") from None
        try:
            self._client = boto3.client(
                "dynamodb", region_name=target.get("region") or None,
                config=Config(connect_timeout=min(CONNECT_TIMEOUT_CAP_SECONDS, self.timeout_seconds),
                              read_timeout=self.timeout_seconds, retries={"max_attempts": 2}),
            )
        except Exception as exc:
            raise AdapterError(classify(exc), "dynamodb client") from None

    def describe_limits(self) -> dict:
        return self._client.describe_limits()

    def set_deadline(self, check) -> None:
        self._deadline_check = check

    def list_tables(self, limit: int) -> tuple[list, bool]:
        names: list[str] = []
        kwargs: dict = {"Limit": min(100, max(1, limit))}
        while True:
            self._deadline_check()
            page = self._client.list_tables(**kwargs)
            names.extend(page.get("TableNames", []))
            nxt = page.get("LastEvaluatedTableName")
            if len(names) > limit:
                return names[:limit], True
            if not nxt:
                return names, False
            kwargs["ExclusiveStartTableName"] = nxt

    def describe_table(self, name: str) -> dict:
        return self._client.describe_table(TableName=name).get("Table", {})

    def describe_time_to_live(self, name: str) -> dict:
        return self._client.describe_time_to_live(TableName=name).get("TimeToLiveDescription", {})

    def describe_continuous_backups(self, name: str) -> dict:
        return self._client.describe_continuous_backups(TableName=name).get("ContinuousBackupsDescription", {})

    def list_tags(self, resource_arn: str) -> list:
        tags: list = []
        token = None
        while True:
            self._deadline_check()
            kwargs = {"ResourceArn": resource_arn}
            if token:
                kwargs["NextToken"] = token
            page = self._client.list_tags_of_resource(**kwargs)
            tags.extend(page.get("Tags", []))
            token = page.get("NextToken")
            if not token or len(tags) > 200:
                return tags[:200]

    def close(self) -> None:
        return None


_FACTORIES = {
    "mysql": MySqlAdapter,
    "postgresql": PostgresAdapter,
    "sqlserver": SqlServerAdapter,
    "oracle": OracleAdapter,
    "dynamodb": DynamoDbAdapter,
}

VALKEY_SOURCES = ("redis_protocol", "elasticache")


def default_client_factory(engine: str, target: dict, options: dict | None = None):
    """``capture_target`` 의 기본 클라이언트 팩토리. 테스트는 이 자리를 가짜로 대체한다."""
    options = options or {}
    if engine == "valkey":
        source = options.get("valkey_source", "redis_protocol")
        if source not in VALKEY_SOURCES:
            raise AdapterError("invalid_option", f"valkey_source must be one of {VALKEY_SOURCES}")
        return (ElastiCacheAdapter if source == "elasticache" else ValkeyAdapter)(target, options)
    cls = _FACTORIES.get(engine)
    if cls is None:
        raise AdapterError("unsupported_engine", engine)
    return cls(target, options)


# ─────────────────────────────────────────────────────────────────────────────
# 배포 검증용 드라이버 점검 (설정된 엔진의 드라이버가 없으면 fail-closed)
# ─────────────────────────────────────────────────────────────────────────────
_DRIVER_MODULES = {
    "mysql": ("pymysql",),
    "postgresql": ("psycopg2",),
    "sqlserver": ("pyodbc",),
    "oracle": ("oracledb",),
    "valkey": ("redis",),
    "dynamodb": ("boto3",),
}


def probe_driver(engine: str, options: dict | None = None) -> dict:
    """엔진별 드라이버/외부 의존성 가용성을 보고한다.

    배포 검증(기동 시 설정된 엔진 점검)에서 쓰도록 만든 함수다. ``available=False`` 면
    해당 엔진은 '수집 생략'이 아니라 검증 실패로 다뤄야 한다.
    """
    engine = (engine or "").lower()
    options = options or {}
    if engine == "valkey" and options.get("valkey_source") == "elasticache":
        modules = ("boto3",)
    else:
        modules = _DRIVER_MODULES.get(engine, ())
    if not modules:
        return {"engine": engine, "available": False, "error": f"unsupported_engine: {engine}"}
    import importlib
    for name in modules:
        try:
            module = importlib.import_module(name)
        except ImportError:
            return {"engine": engine, "available": False, "error": f"driver_unavailable: {name}"}
        if name == "pyodbc":
            wanted = options.get("odbc_driver") or "ODBC Driver 18 for SQL Server"
            try:
                installed = list(module.drivers())
            except Exception:  # noqa: BLE001
                installed = []
            if wanted not in installed:
                return {"engine": engine, "available": False,
                        "error": f"driver_unavailable: ODBC driver '{wanted}' (system package msodbcsql18)"}
    return {"engine": engine, "available": True}
