"""Daily 메타데이터 수집기 — 적용 중인 파라미터 + 스키마/오브젝트/계정 메타데이터.

계약(daily-core 와 고정)
    from daily.collectors import capture_target
    snapshot = capture_target(target, client_factory=None)

반환
    {schema_version: 1, engine, captured_at(ISO UTC), parameters{name: JSONValue},
     objects{key: {"scope": str, ...}}, coverage{scope: {"complete": bool, "error"?: str}},
     errors: [str]}

원칙
- **삭제 안전성**: 모든 오브젝트는 ``scope`` 를 갖고, 그 스코프의 coverage 가 complete 일 때만
  비교 대상이 된다. 권한 부족/truncation/타임아웃은 complete=False 이며 절대 삭제로 해석될 수 없다.
- **가시성 증명**: 쿼리 성공만으로 complete 하지 않는다. 권한으로 필터링되는 카탈로그(MySQL
  information_schema, SQL Server 메타데이터 가시성, Oracle dba_*)는 사전 가시성 조회로
  전체 가시성을 확인하지 못하면 스코프를 incomplete 로 표시한 뒤 수집한 범위만 담는다.
- **비밀값 미수집**: 비밀번호/인증 해시/토큰/키는 수집하지 않는다. 파라미터 이름/값 모두
  정규식으로 걸러 ``<redacted:...>`` 로 바꾼다. 정의(뷰/루틴/트리거 본문)는 기본적으로
  sha256 해시만 저장하고, 구조 정의(인덱스/제약)는 문자열 리터럴을 마스킹해 저장한다.
- **업무 데이터 미수집**: 카탈로그/Describe API 만 사용한다. 행 조회, Redis 키 스캔,
  DynamoDB Scan/Query/GetItem 은 없다.
- **총 소요시간 한도(소프트, 증명된 상한 없음)**: ``timeout_seconds`` 는 capture 전체에
  적용되는 협조적 deadline 이다(쿼리당 아님). 만료 후 새 쿼리/새 페이지를 시작하지 않을 뿐,
  이미 전송된 호출을 중단하지 못한다. capture 1회(및 tick 1회)의 전체 소요에 대한 상한은
  증명되지 않았다: DNS·연결·소켓 read·재시도·스냅샷 I/O 가 추가로 누적될 수 있다.
  상한이 필요하면 프로세스/스케줄러 수준의 외부 타임아웃으로 강제해야 한다.
- **파일 미작성**: 스냅샷은 메모리로만 반환한다.
- **변동값 배제**: 행수/크기/통계시각 등 매일 바뀌는 값은 담지 않는다(허위 변경 통지 방지).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date, datetime, timezone
from decimal import Decimal

from . import adapters
from . import queries

SCHEMA_VERSION = 1
PARAMETERS_SCOPE = "parameters"
INSTANCE_SCOPE = "instance"
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle", "valkey", "dynamodb")

REDACTED_NAME = "<redacted:secret-name>"
REDACTED_VALUE = "<redacted:secret-value>"
_MAX_PLAIN_VALUE_CHARS = 512


class CaptureConfigError(ValueError):
    """target/options 가 계약을 어겼다 — 수집을 시작하지 않는다(총체적 실패)."""


class CaptureFailed(RuntimeError):
    """접속/인증 불가 등 총체적 실패. 스코프 단위 실패는 예외가 아니다."""


# ─────────────────────────────────────────────────────────────────────────────
# options 검증 (알 수 없는 키는 fail-closed)
# ─────────────────────────────────────────────────────────────────────────────
_OPTION_SPEC: dict[str, tuple] = {
    # name: (type, default, min, max)
    "databases": (list, None, None, None),
    "schemas": (list, None, None, None),
    "tables": (list, None, None, None),
    "max_databases": (int, 50, 1, 500),
    "max_objects_per_scope": (int, 5000, 1, 200000),
    "max_rows_per_query": (int, 20000, 1, 500000),
    "max_bytes": (int, 5_000_000, 10_000, 200_000_000),
    "max_definition_chars": (int, 2000, 64, 100_000),
    "include_masked_definitions": (bool, False, None, None),
    "include_routine_source": (bool, True, None, None),
    "tls_required": (bool, True, None, None),
    "tls_ca_bundle": (str, None, None, None),
    "odbc_driver": (str, None, None, None),
    "service_name": (str, None, None, None),
    "wallet_location": (str, None, None, None),
    "parameters_database": (str, None, None, None),
    "valkey_source": (str, "redis_protocol", None, None),
    "elasticache_cluster_id": (str, None, None, None),
    "elasticache_replication_group_id": (str, None, None, None),
    "dynamodb_include_tags": (bool, False, None, None),
    "dynamodb_include_continuous_backups": (bool, True, None, None),
    "dynamodb_max_tables": (int, 200, 1, 2500),
    # all = legacy full capture. parameters/schema are the selective components used by
    # daily.scoped_capture: each runs only its own queries (no schema scan for parameters).
    "capture_scopes": (str, "all", None, None),
    # Oracle: read instance-level v$system_parameter instead of session-level v$parameter.
    "applied_parameters_only": (bool, False, None, None),
}

CAPTURE_SCOPES = ("all", "parameters", "schema")
_SCHEMA_CAPABLE = ("mysql", "postgresql", "sqlserver", "oracle")

_REQUIRED_LIST_OPTION = {
    "mysql": "databases",
    "postgresql": "databases",
    "sqlserver": "databases",
    "oracle": "schemas",
}

_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_$#. -]{1,128}")


def _options(engine: str, raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise CaptureConfigError("options must be a dict")
    unknown = sorted(set(raw) - set(_OPTION_SPEC))
    if unknown:
        raise CaptureConfigError(f"unknown options: {unknown}")
    out: dict = {}
    for name, (typ, default, lo, hi) in _OPTION_SPEC.items():
        if name not in raw or raw[name] is None:
            out[name] = [] if typ is list and default is None else default
            continue
        value = raw[name]
        if typ is bool:
            if not isinstance(value, bool):
                raise CaptureConfigError(f"option {name} must be boolean")
        elif typ is int:
            if isinstance(value, bool) or not isinstance(value, int) or not (lo <= value <= hi):
                raise CaptureConfigError(f"option {name} must be an int in {lo}..{hi}")
        elif typ is str:
            if not isinstance(value, str) or not value.strip():
                raise CaptureConfigError(f"option {name} must be a non-empty string")
            value = value.strip()
        elif typ is list:
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                raise CaptureConfigError(f"option {name} must be a list of non-empty strings")
            value = [v.strip() for v in value]
            if len(value) != len(set(value)):
                raise CaptureConfigError(f"option {name} has duplicates")
        out[name] = value
    if out["valkey_source"] not in adapters.VALKEY_SOURCES:
        raise CaptureConfigError(f"valkey_source must be one of {adapters.VALKEY_SOURCES}")
    for name in ("databases", "schemas", "tables"):
        for item in out[name]:
            if not _IDENTIFIER_RE.fullmatch(item):
                raise CaptureConfigError(f"option {name} contains an unsafe identifier")
    if out["capture_scopes"] not in CAPTURE_SCOPES:
        raise CaptureConfigError(f"capture_scopes must be one of {CAPTURE_SCOPES}")
    if out["capture_scopes"] == "parameters":
        if out["databases"] or out["schemas"] or out["tables"]:
            raise CaptureConfigError("capture_scopes=parameters does not accept databases/schemas/tables")
        return out
    if out["capture_scopes"] == "schema" and engine not in _SCHEMA_CAPABLE:
        raise CaptureConfigError(f"capture_scopes=schema is unsupported for engine {engine}")
    required = _REQUIRED_LIST_OPTION.get(engine)
    if required and not out[required]:
        raise CaptureConfigError(f"{engine} requires explicit options.{required} (no blind cross-database scan)")
    if required and len(out[required]) > out["max_databases"]:
        raise CaptureConfigError(f"options.{required} exceeds max_databases={out['max_databases']}")
    return out


def _engine(target: dict) -> str:
    if not isinstance(target, dict):
        raise CaptureConfigError("target must be a dict")
    engine = str(target.get("engine") or "").strip().lower()
    if engine not in ENGINES:
        raise CaptureConfigError(f"unsupported engine: {engine or '(missing)'}")
    return engine


# ─────────────────────────────────────────────────────────────────────────────
# deadline / budget
# ─────────────────────────────────────────────────────────────────────────────
class _Deadline:
    """capture 전체에 적용되는 단일 마감시한.

    강한 보장이 아니다. 새 호출/다음 페이지를 '시작하지 않는' 협조적 마감시한이며,
    이미 전송된 개별 호출은 드라이버/boto3 타임아웃으로만 끊긴다. capture 전체 소요에 대해
    증명된 상한은 없다(DNS·연결·재시도·스냅샷 I/O 누적). 외부 타임아웃으로 강제해야 한다.
    """

    def __init__(self, seconds: int):
        self.total = seconds
        self._expires = time.monotonic() + seconds

    def remaining(self) -> float:
        return self._expires - time.monotonic()

    def check(self) -> None:
        if self.remaining() <= 0:
            raise adapters.AdapterError("timeout", f"capture deadline {self.total}s exceeded")


class _Budget:
    """스코프별 오브젝트 수 상한 + capture 전체 바이트 상한."""

    def __init__(self, options: dict):
        self._max_objects = options["max_objects_per_scope"]
        self._max_bytes = options["max_bytes"]
        self._bytes = 0
        self._scope_count = 0

    def begin_scope(self) -> None:
        self._scope_count = 0

    @property
    def scope_objects(self) -> int:
        return self._scope_count

    def add(self, capture: dict, key: str, record: dict) -> None:
        if "scope" not in record:
            raise CaptureConfigError(f"object {key} is missing the scope field")
        self._scope_count += 1
        if self._scope_count > self._max_objects:
            raise adapters.AdapterError("truncated", f"object limit {self._max_objects} exceeded in scope")
        payload = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
        self._bytes += len(payload.encode("utf-8"))
        if self._bytes > self._max_bytes:
            raise adapters.AdapterError("truncated", f"byte limit {self._max_bytes} exceeded")
        if key in capture["objects"]:
            raise CaptureConfigError(f"duplicate object key: {key}")
        capture["objects"][key] = record


# ─────────────────────────────────────────────────────────────────────────────
# 값 정리 / 비밀값 제거
# ─────────────────────────────────────────────────────────────────────────────
_SECRET_NAME_RE = re.compile(
    r"(password|passwd|pwd|secret|credential|token|private[_-]?key|auth[_-]?string|"
    r"keyring|keystore|wallet|ssl[_-]?key|tls[_-]?key|api[_-]?key|access[_-]?key|"
    r"masterauth|requirepass|sa[_-]?pwd|encryption[_-]?key|passphrase)", re.I)
_SECRET_VALUE_RE = re.compile(
    r"(://[^/\s:@]+:[^/\s@]+@)|((?i:password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*\S)")
_STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")
_DOLLAR_BODY_RE = re.compile(r"\$([A-Za-z_]*)\$.*?\$\1\$", re.S)


def is_secret_name(name: str) -> bool:
    return bool(_SECRET_NAME_RE.search(name or ""))


def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        try:
            return int(value) if value == value.to_integral_value() else float(value)
        except (ValueError, ArithmeticError):
            return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes:{len(bytes(value))}>"
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if isinstance(value, (set, frozenset)):
            items = sorted(items, key=lambda v: str(v))
        return [_jsonable(v) for v in items]
    return str(value)


def _secret_fingerprint(value):
    """[FullScan3x B2-D11] 비밀 계열 '이름'으로 가릴 때도 값 지문을 남겨 변경(정책 약화 등)은 탐지되게 한다.

    sanitize_value 의 긴값 처리와 동일 규약(<redacted:...:sha256=...>). 고정 상수(REDACTED_NAME)로
    저장하면 두 날 모두 같아 비밀번호 정책 약화처럼 통지가치 높은 드리프트가 구조적으로 통지되지 않는다.
    값 None/빈값은 지문 없이 표식만 남긴다.
    """
    if value is None or str(value) == "":
        return REDACTED_NAME
    return f"<redacted:secret-name:sha256={hashlib.sha256(str(value).encode('utf-8')).hexdigest()[:16]}>"


def sanitize_value(value, *, name: str | None = None):
    """비밀처럼 보이는 값/과도하게 긴 값을 보수적으로 치환한다.

    ``name`` 은 그 값을 담고 있던 키 이름이다. 키 이름이 비밀 계열이면 값 패턴과 무관하게
    가린다(예: 따옴표·구분자 없는 날값 비밀). dict/list 는 키를 따라 재귀 적용한다.
    """
    value = _jsonable(value)
    if isinstance(value, dict):
        return {k: sanitize_value(v, name=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_value(v, name=name) for v in value]
    if name and is_secret_name(name) and value is not None:
        return _secret_fingerprint(value)
    if isinstance(value, str):
        if _SECRET_VALUE_RE.search(value):
            return REDACTED_VALUE
        if len(value) > _MAX_PLAIN_VALUE_CHARS:
            return f"<truncated:sha256={hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]}:{len(value)}chars>"
    return value


def sanitize_parameter(name: str, value):
    """적용 파라미터 1건을 (이름, 저장값) 으로 정리한다. 비밀 파라미터는 값만 가린다."""
    if is_secret_name(name):
        return name, _secret_fingerprint(value)
    return name, sanitize_value(value, name=name)


def mask_literals(text: str) -> str:
    """SQL 문자열 리터럴/달러인용 본문을 ``?`` 로 치환해 비밀·업무 리터럴을 제거한다."""
    if not text:
        return ""
    masked = _DOLLAR_BODY_RE.sub("$$?$$", text)
    masked = _STRING_LITERAL_RE.sub("?", masked)
    return re.sub(r"\s+", " ", masked).strip()


def _digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


_SAFE_DEFAULT_RE = re.compile(
    r"^(?:null|true|false|-?\d+(?:\.\d+)?|''|\"\"|"
    r"current_timestamp(?:\(\d*\))?|current_date|current_time|localtime(?:stamp)?|"
    r"now\(\)|sysdate|systimestamp|getdate\(\)|getutcdate\(\)|"
    r"newid\(\)|newsequentialid\(\)|uuid\(\)|gen_random_uuid\(\))$", re.I)


def column_default(name: str, raw, options: dict):
    """컬럼 DEFAULT 를 평문 리터럴 없이 저장한다.

    DEFAULT 는 엔진마다 식/날리터럴이 섞여 들어온다(MySQL I_S 는 따옴표 없는 날값을 준다).
    따라서 비밀 계열 컬럼명은 이름 기준으로 먼저 가리고, 그 외에도 안전 식 allowlist 를
    벗어나면 지문(sha256)만 남긴다. 전일 대비 변경 탐지는 지문으로 유지된다.
    """
    del options  # DEFAULT 는 마스킹 옵트인과 무관하게 항상 안전식 평문 또는 지문이다.
    text = "" if raw is None else str(raw)
    if not text.strip():
        return None
    digest = f"sha256={_digest(text)[:16]}"
    if is_secret_name(name or ""):
        return f"<redacted:secret-name:{digest}>"
    stripped = text.strip()
    if _SAFE_DEFAULT_RE.match(stripped):
        return stripped
    # 인용 리터럴 제거만으로는 남은 날문자열이 안전하다는 증명이 되지 않는다. 안전 식
    # allowlist 를 벗어난 DEFAULT 는 include_masked_definitions 여부와 무관하게 지문만 남긴다.
    return f"<expr:{digest}>"


def structural_definition(text, options: dict) -> dict:
    """인덱스/제약 등 구조 정의: 리터럴 마스킹 후 저장(+해시)."""
    text = "" if text is None else str(text)
    masked = mask_literals(text)
    limit = options["max_definition_chars"]
    return {
        "definition_masked": masked[:limit],
        "definition_truncated": len(masked) > limit,
        "definition_sha256": _digest(text),
    }


def body_definition(text, options: dict) -> dict:
    """뷰/루틴/트리거 본문: 기본은 해시만(비밀 리터럴 위험). 마스킹 본문은 옵션."""
    text = "" if text is None else str(text)
    out = {"definition_sha256": _digest(text), "definition_chars": len(text)}
    if options["include_masked_definitions"]:
        masked = mask_literals(text)
        limit = options["max_definition_chars"]
        out["definition_masked"] = masked[:limit]
        out["definition_truncated"] = len(masked) > limit
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 스코프 실행
# ─────────────────────────────────────────────────────────────────────────────
def _db_scope(name: str) -> str:
    return f"database={name}"


def _schema_scope(name: str) -> str:
    return f"schema={name}"


def _table_scope(name: str) -> str:
    return f"table={name}"


def _mark_incomplete(capture: dict, scope: str, classification: str) -> None:
    """가시성 부족 등 사전 판정으로 스코프를 incomplete 로 고정한다(수집은 계속)."""
    entry = capture["coverage"].get(scope)
    if entry and entry.get("error"):
        return
    capture["coverage"][scope] = {"complete": False, "error": classification}
    capture["errors"].append(f"{scope}: {classification}")


def validate_options(engine: str, options: dict | None = None) -> dict:
    """옵션 allowlist 검증 + 기본값 적용본 반환(배포 전 설정 검증용 공개 API).

    Raises:
        CaptureConfigError: 지원하지 않는 엔진이거나 옵션 이름/타입/범위 위반.
    """
    return _options(_engine({"engine": engine}), options or {})


def _run_scope(capture: dict, scope: str, budget: _Budget, fn, *, empty_is_provable: bool = True) -> bool:
    """스코프 1개를 수집한다. 실패는 예외가 아니라 incomplete 로 기록한다.

    ``empty_is_provable=False`` 는 "0건이 정말 빈 스코프인지 권한 필터링인지 증명할 수 없다"는
    뜻이다. 이때 0건 수집은 complete 로 승격하지 않으므로 삭제 판정으로 이어지지 않는다.
    """
    budget.begin_scope()
    pre = capture["coverage"].get(scope) or {}
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 — 분류 문자열만 노출한다
        classification = adapters.classify(exc)
        capture["coverage"][scope] = {"complete": False, "error": classification}
        capture["errors"].append(f"{scope}: {classification}")
        return False
    if pre.get("error"):
        capture["coverage"][scope] = {"complete": False, "error": pre["error"]}
        return False
    if not empty_is_provable and budget.scope_objects == 0:
        classification = ("unverifiable_empty_scope: zero objects cannot be distinguished from "
                          "privilege-filtered metadata")
        capture["coverage"][scope] = {"complete": False, "error": classification}
        capture["errors"].append(f"{scope}: {classification}")
        return False
    capture["coverage"][scope] = {"complete": True}
    return True


def _wants(options: dict) -> tuple[bool, bool, bool]:
    """(parameters, instance, objects) scopes requested by ``capture_scopes``."""
    mode = options["capture_scopes"]
    return mode in ("all", "parameters"), mode == "all", mode in ("all", "schema")


def _rows(client, sql: str, deadline: _Deadline, options: dict, *, params=None, database=None) -> list[dict]:
    deadline.check()
    return client.rows(sql, params, database=database, max_rows=options["max_rows_per_query"])


def _group(rows: list[dict], *keys: str) -> dict:
    out: dict = {}
    for row in rows:
        key = tuple(row.get(k) for k in keys)
        out.setdefault(key if len(keys) > 1 else key[0], []).append(row)
    return out


def _params_from_rows(rows: list[dict], name_key: str, value_key: str, extra: tuple = ()) -> dict:
    out: dict = {}
    for row in rows:
        raw_name = row.get(name_key)
        if raw_name is None:
            continue
        name, value = sanitize_parameter(str(raw_name), row.get(value_key))
        if extra:
            detail = {"value": value}
            for key in extra:
                if key in row:
                    detail[key] = sanitize_value(row.get(key)) if key != "value" else value
            out[name] = detail
        else:
            out[name] = value
    return out


def complete_scopes(capture: dict) -> set:
    """비교·삭제 판정에 쓸 수 있는 스코프(양쪽 complete 조건의 한쪽)."""
    return {s for s, c in (capture.get("coverage") or {}).items() if c.get("complete")}


# ─────────────────────────────────────────────────────────────────────────────
# MySQL
# ─────────────────────────────────────────────────────────────────────────────
def _collect_mysql(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    q = queries.load("mysql")
    budget = _Budget(options)
    want_parameters, want_instance, want_objects = _wants(options)

    def parameters():
        rows = _rows(client, q["parameters"], deadline, options)
        capture["parameters"].update(_params_from_rows(rows, "variable_name", "value"))

    if want_parameters:
        _run_scope(capture, PARAMETERS_SCOPE, budget, parameters)
    if not (want_instance or want_objects):
        return

    # 가시성 증명: information_schema 는 권한 있는 오브젝트만 보여주므로 전역 SELECT 가 없으면
    # '빈 결과'와 '권한 부족'을 구분할 수 없다 → 모든 오브젝트 스코프를 incomplete 로 고정.
    full_visibility = False
    try:
        grants = _rows(client, q["visibility"], deadline, options)
        # [FullScan3x B2-D02] 행을 join 하면 [^\n] 가 행 경계를 넘어 'SELECT ON db.* ... USAGE ON *.*' 를
        #   전역 SELECT 로 오판한다(삭제 안전성 1차 방어선 우회). 반드시 '행 단위'로 판정한다.
        grant_lines = [str(v).upper() for row in grants for v in row.values()]
        has_global = False
        has_revoke = False
        for line in grant_lines:
            if re.match(r"^\s*REVOKE\b", line):
                has_revoke = True  # partial_revokes 가능성 → 전역 SELECT 보장 불가
            # 한 행 안에서 ALL PRIVILEGES 또는 (USAGE 가 아닌) SELECT 가 *.* 에 부여됐는지
            if re.search(r"^\s*GRANT\s+(ALL PRIVILEGES|[A-Z_, ]*\bSELECT\b[A-Z_, ]*)\s+ON\s+\*\.\*", line):
                has_global = True
        # REVOKE 가 하나라도 있으면 보수적으로 full_visibility=False (부분 회수로 전역 SELECT 가 깨질 수 있음)
        full_visibility = bool(has_global and not has_revoke)
    except Exception as exc:  # noqa: BLE001
        capture["errors"].append(f"{INSTANCE_SCOPE}: visibility probe failed: {adapters.classify(exc)}")
    if not full_visibility:
        classification = "permission_denied: global SELECT (*.*) required for full catalog visibility"
        if want_instance:
            _mark_incomplete(capture, INSTANCE_SCOPE, classification)
        for db in options["databases"]:
            _mark_incomplete(capture, _db_scope(db), classification)

    def instance():
        for row in _rows(client, q["users"], deadline, options):
            key = f"user:{row.get('user')}@{row.get('host')}"
            budget.add(capture, key, {
                "scope": INSTANCE_SCOPE, "kind": "user",
                "user": row.get("user"), "host": row.get("host"),
                "auth_plugin": row.get("plugin"),
                "account_locked": _jsonable(row.get("account_locked")),
                "password_expired": _jsonable(row.get("password_expired")),
                "password_lifetime": _jsonable(row.get("password_lifetime")),
                "password_require_current": _jsonable(row.get("password_require_current")),
                "resource_limits": {k: _jsonable(row.get(k)) for k in
                                    ("max_questions", "max_updates", "max_connections", "max_user_connections")},
            })
        for grantee, rows in sorted(_group(_rows(client, q["user_privileges"], deadline, options), "grantee").items()):
            budget.add(capture, f"global_privileges:{grantee}", {
                "scope": INSTANCE_SCOPE, "kind": "global_privileges", "grantee": grantee,
                "privileges": sorted({f"{r.get('privilege_type')}"
                                      f"{'/GRANT' if str(r.get('is_grantable')).upper() == 'YES' else ''}"
                                      for r in rows}),
            })

    if want_instance:
        _run_scope(capture, INSTANCE_SCOPE, budget, instance, empty_is_provable=full_visibility)

    for db in options["databases"]:
        scope = _db_scope(db)

        def database(db=db, scope=scope):
            for row in _rows(client, q["schemata"], deadline, options, params=(db,)):
                budget.add(capture, f"schema:{db}", {
                    "scope": scope, "kind": "schema", "name": db,
                    "character_set": row.get("default_character_set_name"),
                    "collation": row.get("default_collation_name"),
                })
            columns = _group(_rows(client, q["columns"], deadline, options, params=(db,)), "table_name")
            stats = _group(_rows(client, q["statistics"], deadline, options, params=(db,)), "table_name")
            constraints = _group(_rows(client, q["table_constraints"], deadline, options, params=(db,)), "table_name")
            fks = _group(_rows(client, q["referential_constraints"], deadline, options, params=(db,)), "table_name")
            parts = _group(_rows(client, q["partitions"], deadline, options, params=(db,)), "table_name")
            for row in _rows(client, q["tables"], deadline, options, params=(db,)):
                table = row.get("table_name")
                indexes: dict = {}
                for stat in stats.get(table, []):
                    idx = indexes.setdefault(stat.get("index_name"), {
                        "unique": str(stat.get("non_unique")) in ("0", "False"),
                        "index_type": stat.get("index_type"), "columns": [],
                    })
                    idx["columns"].append({
                        "column": stat.get("column_name"), "position": _jsonable(stat.get("seq_in_index")),
                        "collation": stat.get("collation"), "sub_part": _jsonable(stat.get("sub_part")),
                        "expression": mask_literals(str(stat.get("expression") or "")) or None,
                    })
                budget.add(capture, f"table:{db}.{table}", {
                    "scope": scope, "kind": "table", "database": db, "name": table,
                    "table_type": row.get("table_type"), "engine": row.get("engine"),
                    "row_format": row.get("row_format"), "collation": row.get("table_collation"),
                    "create_options": row.get("create_options"),
                    "columns": [{
                        "name": c.get("column_name"), "position": _jsonable(c.get("ordinal_position")),
                        "type": c.get("column_type"), "nullable": c.get("is_nullable"),
                        "default": column_default(c.get("column_name"), c.get("column_default"), options),
                        "character_set": c.get("character_set_name"), "collation": c.get("collation_name"),
                        "extra": c.get("extra"),
                        "generation_expression": mask_literals(str(c.get("generation_expression") or "")) or None,
                    } for c in columns.get(table, [])],
                    "indexes": indexes,
                    "constraints": [{"name": c.get("constraint_name"), "type": c.get("constraint_type"),
                                     "enforced": c.get("enforced")} for c in constraints.get(table, [])],
                    "foreign_keys": [{"name": f.get("constraint_name"),
                                      "referenced_table": f.get("referenced_table_name"),
                                      "unique_constraint": f.get("unique_constraint_name"),
                                      "match_option": f.get("match_option"),
                                      "update_rule": f.get("update_rule"), "delete_rule": f.get("delete_rule")}
                                     for f in fks.get(table, [])],
                    "partitions": [{"name": pt.get("partition_name"), "subpartition": pt.get("subpartition_name"),
                                    "method": pt.get("partition_method"),
                                    "subpartition_method": pt.get("subpartition_method"),
                                    "expression": mask_literals(str(pt.get("partition_expression") or "")) or None,
                                    "description": mask_literals(str(pt.get("partition_description") or "")) or None,
                                    "position": _jsonable(pt.get("partition_ordinal_position"))}
                                   for pt in parts.get(table, [])],
                })
            for row in _rows(client, q["views"], deadline, options, params=(db,)):
                budget.add(capture, f"view:{db}.{row.get('table_name')}", {
                    "scope": scope, "kind": "view", "database": db, "name": row.get("table_name"),
                    "check_option": row.get("check_option"), "updatable": row.get("is_updatable"),
                    "definer": row.get("definer"), "security_type": row.get("security_type"),
                    "character_set_client": row.get("character_set_client"),
                    "collation_connection": row.get("collation_connection"),
                    **body_definition(row.get("view_definition"), options),
                })
            for row in _rows(client, q["routines"], deadline, options, params=(db,)):
                kind = str(row.get("routine_type") or "routine").lower()
                budget.add(capture, f"{kind}:{db}.{row.get('routine_name')}", {
                    "scope": scope, "kind": kind, "database": db, "name": row.get("routine_name"),
                    "returns": row.get("data_type"), "deterministic": row.get("is_deterministic"),
                    "sql_data_access": row.get("sql_data_access"), "security_type": row.get("security_type"),
                    "definer": row.get("definer"), "parameter_style": row.get("parameter_style"),
                    **body_definition(row.get("routine_definition") if options["include_routine_source"] else "",
                                      options),
                })
            for row in _rows(client, q["triggers"], deadline, options, params=(db,)):
                budget.add(capture, f"trigger:{db}.{row.get('trigger_name')}", {
                    "scope": scope, "kind": "trigger", "database": db, "name": row.get("trigger_name"),
                    "table": row.get("event_object_table"), "timing": row.get("action_timing"),
                    "event": row.get("event_manipulation"), "orientation": row.get("action_orientation"),
                    "definer": row.get("definer"),
                    **body_definition(row.get("action_statement"), options),
                })
            for row in _rows(client, q["events"], deadline, options, params=(db,)):
                budget.add(capture, f"event:{db}.{row.get('event_name')}", {
                    "scope": scope, "kind": "event", "database": db, "name": row.get("event_name"),
                    "event_type": row.get("event_type"), "status": row.get("status"),
                    "interval": f"{_jsonable(row.get('interval_value'))} {row.get('interval_field')}".strip(),
                    "on_completion": row.get("on_completion"), "definer": row.get("definer"),
                    **body_definition(row.get("event_definition"), options),
                })
            schema_privs = _group(_rows(client, q["schema_privileges"], deadline, options, params=(db,)), "grantee")
            table_privs = _group(_rows(client, q["table_privileges"], deadline, options, params=(db,)), "grantee")
            for grantee in sorted(set(schema_privs) | set(table_privs)):
                tables: dict = {}
                for row in table_privs.get(grantee, []):
                    tables.setdefault(row.get("table_name"), []).append(row.get("privilege_type"))
                budget.add(capture, f"privileges:{db}.{grantee}", {
                    "scope": scope, "kind": "privileges", "database": db, "grantee": grantee,
                    "schema_privileges": sorted({r.get("privilege_type") for r in schema_privs.get(grantee, [])}),
                    "table_privileges": {k: sorted(set(v)) for k, v in sorted(tables.items())},
                })

        _run_scope(capture, scope, budget, database, empty_is_provable=full_visibility)


# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL
# ─────────────────────────────────────────────────────────────────────────────
def _collect_postgresql(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    q = queries.load("postgresql")
    budget = _Budget(options)
    want_parameters, want_instance, _ = _wants(options)

    def parameters():
        rows = _rows(client, q["parameters"], deadline, options)
        capture["parameters"].update(
            _params_from_rows(rows, "name", "setting", extra=("unit", "source", "pending_restart", "context")))

    if want_parameters:
        visibility: dict = {}
        try:
            rows = _rows(client, q["visibility"], deadline, options)
            visibility = rows[0] if rows else {}
        except Exception as exc:  # noqa: BLE001
            capture["errors"].append(f"{PARAMETERS_SCOPE}: visibility probe failed: {adapters.classify(exc)}")
        if not (visibility.get("is_superuser") or visibility.get("read_all_settings")):
            _mark_incomplete(capture, PARAMETERS_SCOPE,
                             "permission_denied: pg_read_all_settings required; superuser-only settings are hidden")
        _run_scope(capture, PARAMETERS_SCOPE, budget, parameters)

    def instance():
        members = _group(_rows(client, q["role_members"], deadline, options), "role_name")
        for row in _rows(client, q["roles"], deadline, options):
            name = row.get("rolname")
            budget.add(capture, f"role:{name}", {
                "scope": INSTANCE_SCOPE, "kind": "role", "name": name,
                "attributes": {k: _jsonable(row.get(k)) for k in
                               ("rolsuper", "rolinherit", "rolcreaterole", "rolcreatedb", "rolcanlogin",
                                "rolreplication", "rolbypassrls", "rolconnlimit")},
                "valid_until": _jsonable(row.get("rolvaliduntil")),
                "members": sorted(f"{m.get('member_name')}"
                                  f"{'/ADMIN' if m.get('admin_option') else ''}" for m in members.get(name, [])),
            })
        for row in _rows(client, q["databases"], deadline, options):
            budget.add(capture, f"database:{row.get('datname')}", {
                "scope": INSTANCE_SCOPE, "kind": "database", "name": row.get("datname"),
                "owner": row.get("owner"), "encoding": row.get("encoding"),
                "collate": row.get("datcollate"), "ctype": row.get("datctype"),
                "allow_connections": _jsonable(row.get("datallowconn")),
                "connection_limit": _jsonable(row.get("datconnlimit")),
                "is_template": _jsonable(row.get("datistemplate")),
            })

    if want_instance:
        _run_scope(capture, INSTANCE_SCOPE, budget, instance)

    for db in options["databases"]:
        scope = _db_scope(db)

        def database(db=db, scope=scope):
            for row in _rows(client, q["extensions"], deadline, options, database=db):
                budget.add(capture, f"extension:{db}.{row.get('extname')}", {
                    "scope": scope, "kind": "extension", "database": db, "name": row.get("extname"),
                    "version": row.get("extversion"), "schema": row.get("schema_name"),
                    "relocatable": _jsonable(row.get("extrelocatable")),
                })
            for row in _rows(client, q["schemas"], deadline, options, database=db):
                budget.add(capture, f"schema:{db}.{row.get('nspname')}", {
                    "scope": scope, "kind": "schema", "database": db, "name": row.get("nspname"),
                    "owner": row.get("owner"), "acl": row.get("acl"),
                })
            columns = _group(_rows(client, q["columns"], deadline, options, database=db), "nspname", "relname")
            indexes = _group(_rows(client, q["indexes"], deadline, options, database=db), "schemaname", "tablename")
            constraints = _group(_rows(client, q["constraints"], deadline, options, database=db), "nspname", "relname")
            for row in _rows(client, q["relations"], deadline, options, database=db):
                ns, rel = row.get("nspname"), row.get("relname")
                budget.add(capture, f"relation:{db}.{ns}.{rel}", {
                    "scope": scope, "kind": "relation", "database": db, "schema": ns, "name": rel,
                    "relkind": row.get("relkind"), "persistence": row.get("relpersistence"),
                    "row_security": _jsonable(row.get("relrowsecurity")),
                    "replica_identity": row.get("relreplident"),
                    "is_partition": _jsonable(row.get("relispartition")),
                    "access_method": row.get("access_method"), "owner": row.get("owner"),
                    "options": row.get("options"), "acl": row.get("acl"),
                    "columns": [{
                        "name": c.get("attname"), "position": _jsonable(c.get("attnum")),
                        "type": c.get("data_type"), "not_null": _jsonable(c.get("attnotnull")),
                        "identity": c.get("attidentity"), "generated": c.get("attgenerated"),
                        "storage": c.get("attstorage"), "compression": c.get("attcompression"),
                        "collation": c.get("collation_name"),
                        "default": column_default(c.get("attname"), c.get("column_default"), options),
                    } for c in columns.get((ns, rel), [])],
                    "indexes": {i.get("indexname"): structural_definition(i.get("indexdef"), options)
                                for i in indexes.get((ns, rel), [])},
                    "constraints": {c.get("conname"): {
                        "type": c.get("contype"), "deferrable": _jsonable(c.get("condeferrable")),
                        "validated": _jsonable(c.get("convalidated")),
                        **structural_definition(c.get("definition"), options),
                    } for c in constraints.get((ns, rel), [])},
                })
            for row in _rows(client, q["views"], deadline, options, database=db):
                budget.add(capture, f"viewdef:{db}.{row.get('nspname')}.{row.get('relname')}", {
                    "scope": scope, "kind": "view" if row.get("relkind") == "v" else "materialized_view",
                    "database": db, "schema": row.get("nspname"), "name": row.get("relname"),
                    **body_definition(row.get("definition"), options),
                })
            for row in _rows(client, q["routines"], deadline, options, database=db):
                key = f"routine:{db}.{row.get('nspname')}.{row.get('proname')}({row.get('arguments') or ''})"
                budget.add(capture, key, {
                    "scope": scope, "kind": "routine", "database": db, "schema": row.get("nspname"),
                    "name": row.get("proname"), "arguments": row.get("arguments"),
                    "language": row.get("language"), "prokind": row.get("prokind"),
                    "volatility": row.get("provolatile"), "parallel": row.get("proparallel"),
                    "security_definer": _jsonable(row.get("prosecdef")), "config": row.get("config"),
                    **body_definition(row.get("definition") if options["include_routine_source"] else "", options),
                })
            for row in _rows(client, q["triggers"], deadline, options, database=db):
                budget.add(capture, f"trigger:{db}.{row.get('nspname')}.{row.get('relname')}.{row.get('tgname')}", {
                    "scope": scope, "kind": "trigger", "database": db, "schema": row.get("nspname"),
                    "table": row.get("relname"), "name": row.get("tgname"),
                    "enabled": row.get("tgenabled"),
                    **structural_definition(row.get("definition"), options),
                })
            for row in _rows(client, q["publications"], deadline, options, database=db):
                budget.add(capture, f"publication:{db}.{row.get('pubname')}", {
                    "scope": scope, "kind": "publication", "database": db, "name": row.get("pubname"),
                    "all_tables": _jsonable(row.get("puballtables")),
                    "operations": {k: _jsonable(row.get(f"pub{k}")) for k in
                                   ("insert", "update", "delete", "truncate")},
                })

        _run_scope(capture, scope, budget, database)


# ─────────────────────────────────────────────────────────────────────────────
# SQL Server
# ─────────────────────────────────────────────────────────────────────────────
_SQLSERVER_DB_RE = re.compile(r"[A-Za-z0-9_$ -]{1,120}")


def _sqlserver_catalog(db: str) -> str:
    """세 부분 이름에 끼울 카탈로그 이름을 검증한다(식별자 주입 차단, USE 없음)."""
    if not _SQLSERVER_DB_RE.fullmatch(db) or "]" in db:
        raise adapters.AdapterError("invalid_option", "sqlserver database name is not a safe identifier")
    return db


def _collect_sqlserver(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    q = queries.load("sqlserver")
    budget = _Budget(options)
    want_parameters, want_instance, want_objects = _wants(options)
    visibility: dict = {}
    if want_instance or want_objects:
        try:
            rows = _rows(client, q["visibility"], deadline, options)
            visibility = rows[0] if rows else {}
        except Exception as exc:  # noqa: BLE001
            capture["errors"].append(f"{INSTANCE_SCOPE}: visibility probe failed: {adapters.classify(exc)}")
    # [FullScan3x F2] 객체/정의 '전체 가시성'은 sysadmin 또는 VIEW ANY DEFINITION 으로만 보증된다.
    #   (B2-D07 에서 VIEW ANY DATABASE/VIEW SERVER STATE 까지 인정했으나, 이 둘은 DB 목록 열람·서버 상태
    #    조회 권한일 뿐 sys.objects/sys.sql_modules 등 '정의' 가시성을 보장하지 않는다. 권한 없는 날 메타데이터가
    #    권한 있는 객체의 부분집합만 반환해도 예외가 없어, complete=True 로 두면 숨겨진 객체가 removed 로 오탐되고
    #    기준선이 잘못 갱신될 수 있다 → 삭제 오탐.) 따라서 이 둘은 full-metadata 근거에서 제외한다.
    #   VIEW ANY DEFINITION 미지원(구버전)·권한 부재·NULL 이면 complete=False 를 유지(관측 객체는 보존하되
    #   removed 판정/기준선 갱신은 막는다). RDS 에서 대상 DB 의 VIEW DEFINITION 등 범위 권한 확인은 라이브 검증 영역.
    full_metadata = bool(visibility.get("is_sysadmin") or visibility.get("view_any_definition"))

    def parameters():
        rows = _rows(client, q["parameters"], deadline, options)
        # value_in_use 가 실제 적용값이다. value 는 설정된 값(재시작 대기 가능).
        capture["parameters"].update({
            str(r.get("name")): {
                "value": sanitize_value(r.get("value_in_use")),
                "configured_value": sanitize_value(r.get("value")),
                "is_dynamic": _jsonable(r.get("is_dynamic")),
                "is_advanced": _jsonable(r.get("is_advanced")),
            } for r in rows if r.get("name") and not is_secret_name(str(r.get("name")))
        })
        for r in rows:
            name = str(r.get("name") or "")
            if name and is_secret_name(name):
                capture["parameters"][name] = _secret_fingerprint(r.get("value"))  # [B2-D11] 지문 보존(변경 탐지)

    if want_parameters:
        _run_scope(capture, PARAMETERS_SCOPE, budget, parameters)
    if not (want_instance or want_objects):
        return

    if not full_metadata:
        classification = ("permission_denied: VIEW ANY DEFINITION (or sysadmin) required; "
                          "SQL Server metadata visibility filters unprivileged objects")
        if want_instance:
            _mark_incomplete(capture, INSTANCE_SCOPE, classification)
        for db in options["databases"]:
            _mark_incomplete(capture, _db_scope(db), classification)

    def instance():
        members = _group(_rows(client, q["server_role_members"], deadline, options), "role_name")
        perms = _group(_rows(client, q["server_permissions"], deadline, options), "grantee")
        for row in _rows(client, q["server_principals"], deadline, options):
            name = row.get("name")
            budget.add(capture, f"login:{name}", {
                "scope": INSTANCE_SCOPE, "kind": "login", "name": name,
                "type": row.get("type_desc"), "disabled": _jsonable(row.get("is_disabled")),
                "default_database": row.get("default_database_name"),
                "default_language": row.get("default_language_name"),
                "role_members": sorted(m.get("member_name") for m in members.get(name, [])),
                "server_permissions": sorted({f"{p.get('permission_name')}/{p.get('state_desc')}"
                                              for p in perms.get(name, [])}),
            })
        for row in _rows(client, q["databases"], deadline, options):
            budget.add(capture, f"database:{row.get('name')}", {
                "scope": INSTANCE_SCOPE, "kind": "database", "name": row.get("name"),
                "settings": {k: _jsonable(row.get(k)) for k in
                             ("state_desc", "recovery_model_desc", "compatibility_level", "collation_name",
                              "is_read_committed_snapshot_on", "snapshot_isolation_state_desc",
                              "is_auto_create_stats_on", "is_auto_update_stats_on", "is_auto_shrink_on",
                              "page_verify_option_desc", "is_encrypted", "is_query_store_on",
                              "delayed_durability_desc")},
            })

    if want_instance:
        _run_scope(capture, INSTANCE_SCOPE, budget, instance, empty_is_provable=full_metadata)

    for db in options["databases"]:
        scope = _db_scope(db)

        def database(db=db, scope=scope):
            catalog = _sqlserver_catalog(db)
            sql = {name: text.replace("{db}", catalog) for name, text in q.items() if "{db}" in text}
            columns = _group(_rows(client, sql["db_columns"], deadline, options), "schema_name", "object_name")
            index_cols = _group(_rows(client, sql["db_index_columns"], deadline, options),
                                "schema_name", "object_name", "index_name")
            indexes = _group(_rows(client, sql["db_indexes"], deadline, options), "schema_name", "object_name")
            modules = {(r.get("schema_name"), r.get("object_name")): r
                       for r in _rows(client, sql["db_modules"], deadline, options)}
            fks = _group(_rows(client, sql["db_foreign_keys"], deadline, options), "schema_name", "object_name")
            for row in _rows(client, sql["db_objects"], deadline, options):
                sch, name = row.get("schema_name"), row.get("object_name")
                record = {
                    "scope": scope, "kind": str(row.get("type_desc") or "").lower() or "object",
                    "database": db, "schema": sch, "name": name,
                    "columns": [{
                        "name": c.get("column_name"), "position": _jsonable(c.get("column_id")),
                        "type": c.get("type_name"), "max_length": _jsonable(c.get("max_length")),
                        "precision": _jsonable(c.get("precision")), "scale": _jsonable(c.get("scale")),
                        "nullable": _jsonable(c.get("is_nullable")), "identity": _jsonable(c.get("is_identity")),
                        "computed": _jsonable(c.get("is_computed")), "collation": c.get("collation_name"),
                        "default": column_default(c.get("column_name") or c.get("name"),
                                                  c.get("default_definition"), options),
                    } for c in columns.get((sch, name), [])],
                    "indexes": {i.get("index_name"): {
                        "type": i.get("type_desc"), "unique": _jsonable(i.get("is_unique")),
                        "primary_key": _jsonable(i.get("is_primary_key")),
                        "unique_constraint": _jsonable(i.get("is_unique_constraint")),
                        "disabled": _jsonable(i.get("is_disabled")),
                        "fill_factor": _jsonable(i.get("fill_factor")), "padded": _jsonable(i.get("is_padded")),
                        "filter": mask_literals(str(i.get("filter_definition") or "")) or None,
                        "columns": [{"column": ic.get("column_name"), "ordinal": _jsonable(ic.get("key_ordinal")),
                                     "descending": _jsonable(ic.get("is_descending_key")),
                                     "included": _jsonable(ic.get("is_included_column"))}
                                    for ic in index_cols.get((sch, name, i.get("index_name")), [])],
                    } for i in indexes.get((sch, name), [])},
                    "foreign_keys": [{"name": f.get("fk_name"),
                                      "references": f"{f.get('referenced_schema')}.{f.get('referenced_object')}",
                                      "on_delete": f.get("delete_referential_action_desc"),
                                      "on_update": f.get("update_referential_action_desc"),
                                      "disabled": _jsonable(f.get("is_disabled")),
                                      "not_trusted": _jsonable(f.get("is_not_trusted"))}
                                     for f in fks.get((sch, name), [])],
                }
                module = modules.get((sch, name))
                if module is not None:
                    record["module"] = {
                        "uses_ansi_nulls": _jsonable(module.get("uses_ansi_nulls")),
                        "uses_quoted_identifier": _jsonable(module.get("uses_quoted_identifier")),
                        "schema_bound": _jsonable(module.get("is_schema_bound")),
                        **body_definition(module.get("definition") if options["include_routine_source"] else "",
                                          options),
                    }
                budget.add(capture, f"object:{db}.{sch}.{name}", record)
            perms = _group(_rows(client, sql["db_permissions"], deadline, options), "grantee")
            role_members = _group(_rows(client, sql["db_role_members"], deadline, options), "role_name")
            for row in _rows(client, sql["db_principals"], deadline, options):
                name = row.get("name")
                budget.add(capture, f"db_principal:{db}.{name}", {
                    "scope": scope, "kind": "db_principal", "database": db, "name": name,
                    "type": row.get("type_desc"), "default_schema": row.get("default_schema_name"),
                    "authentication": row.get("authentication_type_desc"),
                    "role_members": sorted(m.get("member_name") for m in role_members.get(name, [])),
                    "permissions": sorted({f"{p.get('class_desc')}:{p.get('permission_name')}/{p.get('state_desc')}"
                                           f"#{_jsonable(p.get('major_id'))}.{_jsonable(p.get('minor_id'))}"
                                           for p in perms.get(name, [])}),
                })

        _run_scope(capture, scope, budget, database, empty_is_provable=full_metadata)


# ─────────────────────────────────────────────────────────────────────────────
# Oracle
# ─────────────────────────────────────────────────────────────────────────────
_ORACLE_DICT_GRANTS = ("SELECT ANY DICTIONARY", "SELECT_CATALOG_ROLE", "SYSDBA", "DBA")


def _collect_oracle(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    q = queries.load("oracle")
    budget = _Budget(options)
    want_parameters, want_instance, _ = _wants(options)
    grants: set = set()
    try:
        grants = {str(r.get("grant_name") or "").upper()
                  for r in _rows(client, q["visibility"], deadline, options)}
    except Exception as exc:  # noqa: BLE001
        capture["errors"].append(f"{PARAMETERS_SCOPE}: visibility probe failed: {adapters.classify(exc)}")
    dictionary_visible = bool(grants & set(_ORACLE_DICT_GRANTS))
    if not dictionary_visible:
        classification = ("permission_denied: SELECT ANY DICTIONARY or SELECT_CATALOG_ROLE required "
                          "for v$parameter and dba_* visibility")
        scopes = ([PARAMETERS_SCOPE] if want_parameters else []) + ([INSTANCE_SCOPE] if want_instance else [])
        for scope in scopes + [_schema_scope(s) for s in options["schemas"]]:
            _mark_incomplete(capture, scope, classification)

    def parameters():
        sql = q["system_parameters"] if options["applied_parameters_only"] else q["parameters"]
        rows = _rows(client, sql, deadline, options)
        capture["parameters"].update({
            # [FullScan3x B2-D11] secret-name 도 값 지문을 남겨 변경(정책 약화) 탐지 유지.
            str(r.get("name")): (_secret_fingerprint(r.get("display_value") if r.get("display_value") is not None else r.get("value")) if is_secret_name(str(r.get("name"))) else {
                "value": sanitize_value(r.get("display_value") if r.get("display_value") is not None
                                        else r.get("value")),
                "is_default": _jsonable(r.get("isdefault")),
                "is_modified": _jsonable(r.get("ismodified")),
                "is_adjusted": _jsonable(r.get("isadjusted")),
            }) for r in rows if r.get("name")
        })

    if want_parameters:
        _run_scope(capture, PARAMETERS_SCOPE, budget, parameters)

    def instance():
        sys_privs = _group(_rows(client, q["sys_privileges"], deadline, options), "grantee")
        role_privs = _group(_rows(client, q["role_privileges"], deadline, options), "grantee")
        for row in _rows(client, q["users"], deadline, options):
            name = row.get("username")
            budget.add(capture, f"user:{name}", {
                "scope": INSTANCE_SCOPE, "kind": "user", "name": name,
                "account_status": row.get("account_status"), "profile": row.get("profile"),
                "default_tablespace": row.get("default_tablespace"),
                "temporary_tablespace": row.get("temporary_tablespace"),
                "authentication_type": row.get("authentication_type"),
                "oracle_maintained": row.get("oracle_maintained"), "common": row.get("common"),
                "system_privileges": sorted({f"{p.get('privilege')}"
                                             f"{'/ADMIN' if str(p.get('admin_option')).upper() == 'YES' else ''}"
                                             for p in sys_privs.get(name, [])}),
                "roles": sorted({f"{p.get('granted_role')}"
                                 f"{'/ADMIN' if str(p.get('admin_option')).upper() == 'YES' else ''}"
                                 for p in role_privs.get(name, [])}),
            })
        for profile, rows in sorted(_group(_rows(client, q["profiles"], deadline, options), "profile").items()):
            budget.add(capture, f"profile:{profile}", {
                "scope": INSTANCE_SCOPE, "kind": "profile", "name": profile,
                "limits": {str(r.get("resource_name")): _jsonable(r.get("limit")) for r in rows},
            })

    if want_instance:
        _run_scope(capture, INSTANCE_SCOPE, budget, instance, empty_is_provable=dictionary_visible)

    for owner in options["schemas"]:
        scope = _schema_scope(owner)

        def schema(owner=owner, scope=scope):
            bind = {"owner": owner}
            columns = _group(_rows(client, q["tab_columns"], deadline, options, params=bind), "table_name")
            index_cols = _group(_rows(client, q["index_columns"], deadline, options, params=bind), "index_name")
            indexes = _group(_rows(client, q["indexes"], deadline, options, params=bind), "table_name")
            constraints = _group(_rows(client, q["constraints"], deadline, options, params=bind), "table_name")
            privs = _group(_rows(client, q["tab_privileges"], deadline, options, params=bind), "grantee")
            source: dict = {}
            if options["include_routine_source"]:
                for row in _rows(client, q["source_lines"], deadline, options, params=bind):
                    source.setdefault((row.get("name"), row.get("type")), []).append(str(row.get("text") or ""))
            for row in _rows(client, q["tables"], deadline, options, params=bind):
                table = row.get("table_name")
                budget.add(capture, f"table:{owner}.{table}", {
                    "scope": scope, "kind": "table", "owner": owner, "name": table,
                    "tablespace": row.get("tablespace_name"), "partitioned": row.get("partitioned"),
                    "temporary": row.get("temporary"), "logging": row.get("logging"),
                    "compression": row.get("compression"), "compress_for": row.get("compress_for"),
                    "iot_type": row.get("iot_type"), "cluster": row.get("cluster_name"),
                    "status": row.get("status"), "read_only": row.get("read_only"),
                    "columns": [{
                        "name": c.get("column_name"), "position": _jsonable(c.get("column_id")),
                        "type": c.get("data_type"), "length": _jsonable(c.get("data_length")),
                        "precision": _jsonable(c.get("data_precision")), "scale": _jsonable(c.get("data_scale")),
                        "nullable": c.get("nullable"), "character_set": c.get("character_set_name"),
                        "virtual": c.get("virtual_column"), "identity": c.get("identity_column"),
                        "hidden": c.get("hidden_column"), "default_on_null": c.get("default_on_null"),
                        "default": column_default(c.get("column_name"), c.get("data_default"), options),
                    } for c in columns.get(table, [])],
                    "indexes": {i.get("index_name"): {
                        "type": i.get("index_type"), "uniqueness": i.get("uniqueness"),
                        "compression": i.get("compression"), "partitioned": i.get("partitioned"),
                        "status": i.get("status"), "visibility": i.get("visibility"),
                        "tablespace": i.get("tablespace_name"), "function_status": i.get("funcidx_status"),
                        "columns": [{"column": ic.get("column_name"),
                                     "position": _jsonable(ic.get("column_position")),
                                     "descend": ic.get("descend")}
                                    for ic in index_cols.get(i.get("index_name"), [])
                                    if ic.get("table_name") == table],
                    } for i in indexes.get(table, [])},
                    "constraints": {c.get("constraint_name"): {
                        "type": c.get("constraint_type"), "status": c.get("status"),
                        "validated": c.get("validated"), "deferrable": c.get("deferrable"),
                        "deferred": c.get("deferred"), "references_owner": c.get("r_owner"),
                        "references_constraint": c.get("r_constraint_name"), "delete_rule": c.get("delete_rule"),
                        **structural_definition(c.get("search_condition_vc"), options),
                    } for c in constraints.get(table, [])},
                })
            for row in _rows(client, q["views"], deadline, options, params=bind):
                budget.add(capture, f"view:{owner}.{row.get('view_name')}", {
                    "scope": scope, "kind": "view", "owner": owner, "name": row.get("view_name"),
                    "read_only": row.get("read_only"),
                    **body_definition(row.get("text_vc"), options),
                })
            for row in _rows(client, q["sequences"], deadline, options, params=bind):
                budget.add(capture, f"sequence:{owner}.{row.get('sequence_name')}", {
                    "scope": scope, "kind": "sequence", "owner": owner, "name": row.get("sequence_name"),
                    "min_value": _jsonable(row.get("min_value")), "max_value": _jsonable(row.get("max_value")),
                    "increment_by": _jsonable(row.get("increment_by")), "cycle": row.get("cycle_flag"),
                    "order": row.get("order_flag"), "cache_size": _jsonable(row.get("cache_size")),
                })
            for row in _rows(client, q["triggers"], deadline, options, params=bind):
                budget.add(capture, f"trigger:{owner}.{row.get('trigger_name')}", {
                    "scope": scope, "kind": "trigger", "owner": owner, "name": row.get("trigger_name"),
                    "trigger_type": row.get("trigger_type"), "event": row.get("triggering_event"),
                    "table": f"{row.get('table_owner')}.{row.get('table_name')}",
                    "base_object_type": row.get("base_object_type"), "status": row.get("status"),
                    "action_type": row.get("action_type"),
                    **structural_definition(row.get("when_clause"), options),
                })
            for row in _rows(client, q["schema_objects"], deadline, options, params=bind):
                otype = str(row.get("object_type") or "").upper()
                if otype not in ("PROCEDURE", "FUNCTION", "PACKAGE", "PACKAGE BODY", "TYPE",
                                 "SYNONYM", "MATERIALIZED VIEW", "QUEUE"):
                    continue
                name = row.get("object_name")
                record = {
                    "scope": scope, "kind": otype.lower().replace(" ", "_"), "owner": owner, "name": name,
                    "subobject": row.get("subobject_name"), "status": row.get("status"),
                    "temporary": row.get("temporary"), "generated": row.get("generated"),
                }
                lines = source.get((name, otype))
                if lines is not None:
                    record.update(body_definition("".join(lines), options))
                budget.add(capture, f"{record['kind']}:{owner}.{name}"
                                    f"{'.' + str(row.get('subobject_name')) if row.get('subobject_name') else ''}",
                           record)
            for grantee, rows in sorted(privs.items()):
                tables: dict = {}
                for row in rows:
                    tables.setdefault(row.get("table_name"), []).append(
                        f"{row.get('privilege')}{'/GRANT' if str(row.get('grantable')).upper() == 'YES' else ''}")
                budget.add(capture, f"privileges:{owner}.{grantee}", {
                    "scope": scope, "kind": "privileges", "owner": owner, "grantee": grantee,
                    "object_privileges": {k: sorted(set(v)) for k, v in sorted(tables.items())},
                })

        _run_scope(capture, scope, budget, schema, empty_is_provable=dictionary_visible)


# ─────────────────────────────────────────────────────────────────────────────
# Valkey / Redis (데이터평면) 와 ElastiCache (제어평면)
# ─────────────────────────────────────────────────────────────────────────────
_VALKEY_INFO_FIELDS = ("redis_version", "valkey_version", "redis_mode", "role", "aof_enabled",
                       "cluster_enabled", "rdb_bgsave_in_progress", "maxmemory_policy")
_VALKEY_ACL_DROP = ("passwords", "password", "password_hashes", "passwordhashes")


def _sanitize_acl(user: str, detail: dict) -> dict:
    """ACL 메타데이터에서 비밀번호 해시를 제거하고 개수만 남긴다."""
    out = {"username": user}
    for key, value in (detail or {}).items():
        lowered = str(key).lower().replace("-", "_")
        if lowered in _VALKEY_ACL_DROP:
            items = value if isinstance(value, (list, tuple, set)) else ([value] if value else [])
            out["password_count"] = len(items)
            continue
        value = _jsonable(value)
        if isinstance(value, str):
            value = " ".join(tok for tok in value.split() if not tok.startswith("#") and not tok.startswith(">"))
        elif isinstance(value, list):
            value = [v for v in value if not (isinstance(v, str) and (v.startswith("#") or v.startswith(">")))]
        out[lowered] = value
    out.setdefault("password_count", 0)
    return out


def _collect_valkey_protocol(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    budget = _Budget(options)
    allowlist = queries.allowlist("valkey")

    def parameters():
        collected: dict = {}
        for name in allowlist:
            deadline.check()
            for key, value in (client.config_get(name) or {}).items():
                if key in allowlist and not is_secret_name(key):
                    collected[key] = sanitize_value(value)
        if not collected:
            raise adapters.AdapterError(
                "permission_denied",
                "CONFIG GET returned nothing; managed Valkey blocks CONFIG — use options.valkey_source=elasticache")
        capture["parameters"].update(collected)

    _run_scope(capture, PARAMETERS_SCOPE, budget, parameters)
    if not _wants(options)[1]:
        return

    def instance():
        info: dict = {}
        for section in ("server", "replication", "persistence", "memory"):
            deadline.check()
            info.update(client.info(section) or {})
        budget.add(capture, "server:instance", {
            "scope": INSTANCE_SCOPE, "kind": "server",
            **{field: _jsonable(info[field]) for field in _VALKEY_INFO_FIELDS if field in info},
        })
        for module in client.module_list() or []:
            module = _jsonable(module) if isinstance(module, dict) else {"name": _jsonable(module)}
            budget.add(capture, f"module:{module.get('name')}", {
                "scope": INSTANCE_SCOPE, "kind": "module", "name": module.get("name"),
                "version": module.get("ver") or module.get("version"),
            })
        acl_users = 0
        for entry in client.acl_users() or []:
            username = str(entry).split()[0] if isinstance(entry, str) else str(entry)
            deadline.check()
            detail = client.acl_getuser(username)
            budget.add(capture, f"acl_user:{username}", {
                "scope": INSTANCE_SCOPE, "kind": "acl_user", **_sanitize_acl(username, detail),
            })
            acl_users += 1
        if acl_users == 0:
            # ACL LIST 는 최소 default 사용자를 반환한다. 0건은 권한 필터링/비지원 경로이므로
            # complete 로 승격하면 사용자 삭제로 오판될 수 있다.
            raise adapters.AdapterError(
                "permission_denied",
                "ACL LIST returned no users; the default user must always be visible")

    _run_scope(capture, INSTANCE_SCOPE, budget, instance, empty_is_provable=False)


def _collect_valkey_elasticache(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    budget = _Budget(options)
    cluster: dict = {}
    try:
        deadline.check()
        cluster = _jsonable(client.describe_cluster()) or {}
    except Exception as exc:  # noqa: BLE001
        classification = adapters.classify(exc)
        _mark_incomplete(capture, PARAMETERS_SCOPE, classification)
        if _wants(options)[1]:
            _mark_incomplete(capture, INSTANCE_SCOPE, classification)

    group_name = ((cluster.get("CacheParameterGroup") or {}).get("CacheParameterGroupName")
                  or cluster.get("CacheParameterGroupName"))

    def parameters():
        if not group_name:
            raise adapters.AdapterError("catalog_unavailable", "cache parameter group name not resolved")
        deadline.check()
        collected = {}
        for item in client.describe_parameters(group_name):
            name = str(item.get("ParameterName") or "")
            if not name or is_secret_name(name):
                continue
            collected[name] = {
                "value": sanitize_value(item.get("ParameterValue")),
                "source": item.get("Source"),
                "is_modifiable": _jsonable(item.get("IsModifiable")),
                "minimum_engine_version": item.get("MinimumEngineVersion"),
            }
        if not collected:
            raise adapters.AdapterError("catalog_unavailable", "parameter group returned no parameters")
        capture["parameters"].update(collected)

    _run_scope(capture, PARAMETERS_SCOPE, budget, parameters)
    if not _wants(options)[1]:
        return

    def instance():
        identifier = (cluster.get("CacheClusterId") or cluster.get("ReplicationGroupId")
                      or options.get("elasticache_cluster_id") or options.get("elasticache_replication_group_id"))
        budget.add(capture, f"cluster:{identifier}", {
            "scope": INSTANCE_SCOPE, "kind": "cluster", "name": identifier,
            "engine": cluster.get("Engine"), "engine_version": cluster.get("EngineVersion"),
            "node_type": cluster.get("CacheNodeType"),
            "parameter_group": group_name,
            "parameter_apply_status": (cluster.get("CacheParameterGroup") or {}).get("ParameterApplyStatus"),
            "transit_encryption": _jsonable(cluster.get("TransitEncryptionEnabled")),
            "at_rest_encryption": _jsonable(cluster.get("AtRestEncryptionEnabled")),
            "auth_token_enabled": _jsonable(cluster.get("AuthTokenEnabled")),
            "automatic_failover": cluster.get("AutomaticFailover"),
            "multi_az": cluster.get("MultiAZ"),
            "user_group_ids": _jsonable(cluster.get("UserGroupIds")),
            "snapshot_retention_limit": _jsonable(cluster.get("SnapshotRetentionLimit")),
            "maintenance_window": cluster.get("PreferredMaintenanceWindow"),
        })
        for user in client.describe_users():
            user = _jsonable(user)
            budget.add(capture, f"user:{user.get('UserId')}", {
                "scope": INSTANCE_SCOPE, "kind": "user", "name": user.get("UserId"),
                "user_name": user.get("UserName"), "status": user.get("Status"),
                "engine": user.get("Engine"), "access_string": user.get("AccessString"),
                "authentication_type": (user.get("Authentication") or {}).get("Type"),
                "password_count": (user.get("Authentication") or {}).get("PasswordCount"),
                "user_group_ids": user.get("UserGroupIds"),
            })
        for group in client.describe_user_groups():
            group = _jsonable(group)
            budget.add(capture, f"user_group:{group.get('UserGroupId')}", {
                "scope": INSTANCE_SCOPE, "kind": "user_group", "name": group.get("UserGroupId"),
                "status": group.get("Status"), "engine": group.get("Engine"),
                "user_ids": group.get("UserIds"),
            })

    _run_scope(capture, INSTANCE_SCOPE, budget, instance, empty_is_provable=False)


def _collect_valkey(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    if getattr(client, "source", "redis_protocol") == "elasticache" or options["valkey_source"] == "elasticache":
        _collect_valkey_elasticache(client, capture, options, deadline)
    else:
        _collect_valkey_protocol(client, capture, options, deadline)


# ─────────────────────────────────────────────────────────────────────────────
# DynamoDB (Describe 제어평면 전용)
# ─────────────────────────────────────────────────────────────────────────────
_DYNAMODB_VOLATILE = ("ItemCount", "TableSizeBytes", "LastDecreaseDateTime", "LastIncreaseDateTime",
                      "NumberOfDecreasesToday", "IndexSizeBytes", "LatestStreamArn")


def _dynamodb_throughput(spec: dict) -> dict:
    spec = spec or {}
    return {k: _jsonable(v) for k, v in spec.items() if k not in _DYNAMODB_VOLATILE}


TABLE_MEMBERSHIP_PREFIX = "catalog_table:"


def _collect_dynamodb(client, capture: dict, options: dict, deadline: _Deadline) -> None:
    budget = _Budget(options)

    def parameters():
        deadline.check()
        limits = _jsonable(client.describe_limits()) or {}
        capture["parameters"].update({
            "account_max_read_capacity_units": limits.get("AccountMaxReadCapacityUnits"),
            "account_max_write_capacity_units": limits.get("AccountMaxWriteCapacityUnits"),
            "table_max_read_capacity_units": limits.get("TableMaxReadCapacityUnits"),
            "table_max_write_capacity_units": limits.get("TableMaxWriteCapacityUnits"),
        })

    _run_scope(capture, PARAMETERS_SCOPE, budget, parameters)
    if not _wants(options)[1]:
        return

    tables = list(options["tables"])
    explicit = bool(tables)

    def listing():
        if explicit:
            # 사용자가 목록을 고정한 경로. 멤버십 카탈로그를 만들지 않는다(발굴 결과가 아님).
            return
        deadline.check()
        names, truncated = client.list_tables(options["dynamodb_max_tables"])
        tables.extend(names)
        if truncated:
            # 절단된 열거는 멤버십 증거가 아니다. 카탈로그를 만들지 않고 스코프를 incomplete 로.
            raise adapters.AdapterError("truncated",
                                        f"more than dynamodb_max_tables={options['dynamodb_max_tables']} tables")
        # 열거가 완전히 성공한 경우에만 instance 멤버십 1건을 남긴다. 전일 완전 열거와 비교해야
        # 테이블 삭제가 drift 로 드러난다(불완전 열거는 절대 삭제로 해석되지 않는다).
        # 테이블 1건당 경량 멤버십 오브젝트 1건. 삭제된 이름이 removed 키로 정확히 드러나며
        # (목록 1건을 쓰면 리더측 문자열 절단으로 이름이 가려질 수 있다) 상세는 table=<name>
        # 스코프에 그대로 남는다. 오브젝트 상한을 넘으면 budget 이 truncated 로 끊어
        # instance 스코프가 incomplete 가 되고, 불완전 멤버십은 삭제 근거가 되지 않는다.
        for name in sorted(str(item) for item in names):
            budget.add(capture, f"{TABLE_MEMBERSHIP_PREFIX}{name}", {
                "scope": INSTANCE_SCOPE, "kind": "table_membership", "name": name,
            })

    _run_scope(capture, INSTANCE_SCOPE, budget, listing)

    for name in tables:
        scope = _table_scope(name)

        def table(name=name, scope=scope):
            deadline.check()
            desc = _jsonable(client.describe_table(name)) or {}
            record = {
                "scope": scope, "kind": "table", "name": desc.get("TableName") or name,
                "status": desc.get("TableStatus"),
                "key_schema": desc.get("KeySchema"),
                "attribute_definitions": desc.get("AttributeDefinitions"),
                "billing_mode": (desc.get("BillingModeSummary") or {}).get("BillingMode"),
                "provisioned_throughput": _dynamodb_throughput(desc.get("ProvisionedThroughput")),
                "table_class": (desc.get("TableClassSummary") or {}).get("TableClass"),
                "deletion_protection": desc.get("DeletionProtectionEnabled"),
                "stream_specification": desc.get("StreamSpecification"),
                "sse": {k: v for k, v in (desc.get("SSEDescription") or {}).items()
                        if k in ("Status", "SSEType", "KMSMasterKeyArn")},
                "global_secondary_indexes": [{
                    "name": idx.get("IndexName"), "key_schema": idx.get("KeySchema"),
                    "projection": idx.get("Projection"), "status": idx.get("IndexStatus"),
                    "provisioned_throughput": _dynamodb_throughput(idx.get("ProvisionedThroughput")),
                    "on_demand_throughput": idx.get("OnDemandThroughput"),
                    "warm_throughput": idx.get("WarmThroughput"),
                } for idx in desc.get("GlobalSecondaryIndexes") or []],
                "local_secondary_indexes": [{
                    "name": idx.get("IndexName"), "key_schema": idx.get("KeySchema"),
                    "projection": idx.get("Projection"),
                } for idx in desc.get("LocalSecondaryIndexes") or []],
                "replicas": [{"region": r.get("RegionName"), "status": r.get("ReplicaStatus"),
                              "kms_key": r.get("KMSMasterKeyId")}
                             for r in desc.get("Replicas") or []],
                "on_demand_throughput": desc.get("OnDemandThroughput"),
                "warm_throughput": desc.get("WarmThroughput"),
            }
            deadline.check()
            ttl = _jsonable(client.describe_time_to_live(name)) or {}
            record["time_to_live"] = {"status": ttl.get("TimeToLiveStatus"),
                                      "attribute": ttl.get("AttributeName")}
            if options["dynamodb_include_continuous_backups"]:
                deadline.check()
                backups = _jsonable(client.describe_continuous_backups(name)) or {}
                pitr = backups.get("PointInTimeRecoveryDescription") or {}
                record["continuous_backups"] = {
                    "status": backups.get("ContinuousBackupsStatus"),
                    "pitr_status": pitr.get("PointInTimeRecoveryStatus"),
                    "recovery_period_in_days": pitr.get("RecoveryPeriodInDays"),
                }
            if options["dynamodb_include_tags"] and desc.get("TableArn"):
                deadline.check()
                record["tags"] = sanitize_value({str(t.get("Key")): t.get("Value")
                                                 for t in client.list_tags(desc["TableArn"])})
            budget.add(capture, f"table:{record['name']}", record)

        _run_scope(capture, scope, budget, table)


# ─────────────────────────────────────────────────────────────────────────────
# 진입점
# ─────────────────────────────────────────────────────────────────────────────
_COLLECTORS = {
    "mysql": _collect_mysql,
    "postgresql": _collect_postgresql,
    "sqlserver": _collect_sqlserver,
    "oracle": _collect_oracle,
    "valkey": _collect_valkey,
    "dynamodb": _collect_dynamodb,
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def capture_target(target: dict, *, client_factory=None, session_probe=None) -> dict:
    """대상 1개의 적용 파라미터 + 오브젝트 메타데이터 스냅샷을 수집한다.

    Args:
        target: ``{server_id, db_identifier, engine, region, secret_id, username, endpoint, timeout_seconds, options}``
        client_factory: ``(engine, target, options) -> client``. 테스트 주입용이며
            기본값은 :func:`adapters.default_client_factory` (실 드라이버 접속).
        session_probe: ``(client, phase) -> None`` 로 ``phase`` 는 "before"/"after". 수집과 **같은
            클라이언트(세션)** 에서 역할/식별자를 확인하려는 daily.scoped_capture 용. 예외는 전파된다.

    Returns:
        계약 스키마의 스냅샷. 스코프 단위 실패는 coverage/errors 로만 보고된다.

    Raises:
        CaptureConfigError: target/options 계약 위반 — 수집을 시작하지 않는다.
        CaptureFailed: 접속/인증 불가 등 총체적 실패.
    """
    engine = _engine(target)
    options = _options(engine, target.get("options") or {})
    deadline = _Deadline(adapters.resolve_timeout(target))
    capture = {
        "schema_version": SCHEMA_VERSION,
        "engine": engine,
        "captured_at": _now(),
        "parameters": {},
        "objects": {},
        "coverage": {},
        "errors": [],
    }
    factory = client_factory or adapters.default_client_factory
    try:
        client = factory(engine, target, options)
    except Exception as exc:  # noqa: BLE001 — 분류만 전파(비밀값/DSN 비노출)
        raise CaptureFailed(adapters.classify(exc)) from None
    set_deadline = getattr(client, "set_deadline", None)
    if callable(set_deadline):
        set_deadline(deadline.check)
    try:
        if session_probe is not None:
            session_probe(client, "before")
        _COLLECTORS[engine](client, capture, options, deadline)
        if session_probe is not None:
            session_probe(client, "after")
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    _finalize(capture)
    return capture


def _finalize(capture: dict) -> None:
    """coverage 가 parameters 와 모든 오브젝트 스코프를 덮는지 보장한다(미기재는 incomplete)."""
    capture["coverage"].setdefault(PARAMETERS_SCOPE, {
        "complete": False, "error": "not_collected: parameter scope was never attempted"})
    for key, record in capture["objects"].items():
        scope = record.get("scope")
        if not scope:
            raise CaptureConfigError(f"object {key} is missing the scope field")
        if scope not in capture["coverage"]:
            capture["coverage"][scope] = {
                "complete": False, "error": "coverage_missing: scope was not finalized by the collector"}
            capture["errors"].append(f"{scope}: coverage_missing")
    for scope, entry in capture["coverage"].items():
        if entry.get("complete"):
            entry.pop("error", None)
        elif not entry.get("error"):
            entry["error"] = "incomplete: no classification recorded"
