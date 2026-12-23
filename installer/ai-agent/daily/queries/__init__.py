"""Daily catalog query registry.

데일리 수집은 카탈로그 조회만 한다. SQL 본문을 파이썬에서 조립하지 않고
엔진별 ``<engine>.sql`` 파일에 ``-- name: <key>`` 블록으로 선언한 뒤 이름으로만 꺼내 쓴다.
로더는 적재 시점에 읽기 전용 형태를 fail-closed 로 검증하므로, 쓰기/DDL/다중문
SQL 이 섞이면 수집 자체가 시작되지 않는다.
"""
from __future__ import annotations

import re
from pathlib import Path

_DIR = Path(__file__).resolve().parent
_NAME_RE = re.compile(r"^--\s*name:\s*([a-z0-9_]+)\s*$")
_READ_START_RE = re.compile(r"^(SELECT|WITH|SHOW)\b", re.IGNORECASE)
_FORBIDDEN_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|CREATE|GRANT|REVOKE|MERGE|"
    r"EXEC|EXECUTE|CALL|COMMIT|ROLLBACK|SET|LOCK|VACUUM|ANALYZE|COPY|INTO)\b",
    re.IGNORECASE,
)
_SQL_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
_cache: dict[str, dict[str, str]] = {}
_allowlist_cache: dict[str, tuple[str, ...]] = {}


class QueryError(ValueError):
    """선언된 쿼리가 읽기 전용 계약을 어겼거나 존재하지 않음."""


def _validate(engine: str, name: str, body: str) -> str:
    # [FullScan3x F1 재수정] 범용 주석 제거 로직은 멀티라인 문자열 리터럴의 '--' 를 주석으로 오인해 쓰기문
    #   다중문을 통과시키고, 주석 포함 원문을 반환해 '읽기 전용 계약' 테스트를 깨뜨렸다. 원래의 단순·보수
    #   검증으로 되돌린다. (Oracle source_lines 의 설명 주석은 oracle.sql 의 첫 '-- name:' 앞으로 옮겨
    #   블록 본문이 곧바로 SELECT 로 시작하게 했다 — 로더가 선행 주석을 다룰 필요가 없다.)
    body = body.strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    if not body:
        raise QueryError(f"{engine}.{name}: 본문이 비어 있습니다")
    if ";" in body:
        raise QueryError(f"{engine}.{name}: 여러 문장을 한 블록에 둘 수 없습니다")
    if not _READ_START_RE.match(body):
        raise QueryError(f"{engine}.{name}: SELECT/WITH/SHOW 로만 시작할 수 있습니다")
    hit = _FORBIDDEN_RE.search(body)
    if hit:
        raise QueryError(f"{engine}.{name}: 금지 키워드 '{hit.group(1)}' 가 있습니다")
    return body


def load(engine: str) -> dict[str, str]:
    """엔진의 ``name -> SQL`` 전체를 돌려준다(검증 후 캐시)."""
    engine = engine.lower()
    if engine in _cache:
        return _cache[engine]
    if engine not in _SQL_ENGINES:
        raise QueryError(f"SQL 카탈로그 쿼리가 없는 엔진: {engine}")
    path = _DIR / f"{engine}.sql"
    queries: dict[str, str] = {}
    name: str | None = None
    buf: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _NAME_RE.match(line)
        if m:
            if name:
                queries[name] = _validate(engine, name, "\n".join(buf))
            name, buf = m.group(1), []
            if name in queries:
                raise QueryError(f"{engine}.{name}: 이름이 중복되었습니다")
            continue
        if name:
            buf.append(line)
    if name:
        queries[name] = _validate(engine, name, "\n".join(buf))
    if not queries:
        raise QueryError(f"{engine}: 선언된 쿼리가 없습니다")
    _cache[engine] = queries
    return queries


def get(engine: str, name: str) -> str:
    queries = load(engine)
    if name not in queries:
        raise QueryError(f"{engine}: '{name}' 쿼리가 선언되지 않았습니다")
    return queries[name]


def allowlist(engine: str) -> tuple[str, ...]:
    """SQL 이 아닌 엔진(valkey)의 수집 허용 파라미터 목록."""
    engine = engine.lower()
    if engine in _allowlist_cache:
        return _allowlist_cache[engine]
    path = _DIR / f"{engine}.allowlist"
    if not path.exists():
        raise QueryError(f"{engine}: allowlist 파일이 없습니다")
    items = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            items.append(line)
    if not items:
        raise QueryError(f"{engine}: allowlist 가 비어 있습니다")
    _allowlist_cache[engine] = tuple(dict.fromkeys(items))
    return _allowlist_cache[engine]
