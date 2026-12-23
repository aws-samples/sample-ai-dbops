"""
실행 가능 조치 카탈로그 (Planner 입력, 정책 게이트, Executor 가 같은 정의를 쓴다).

- 여기 없는 조치는 실행 수단이 없다 → 계획에서 "사람 절차"(HUMAN_PROCEDURE)로만 남는다 (FR-PLAN-04).
- policy_action 은 policy/action_policy.yaml 의 액션 이름이다. LOW/MEDIUM/HIGH 는 위험도 표시에만 쓰고,
  모든 조치는 사람 승인 후에만 실행한다 (FR-GATE-04). CRITICAL 은 계획에서 제외한다.
- guard_params 는 1030 tools/*_action_tools.py 가 require_action_allowed 에 넘기는 인자와 정확히 같아야 한다.
  승인 레코드의 params_hash 가 이 값으로 계산되고, Executor 실행 시 같은 값으로 다시 계산해 대조한다.
"""

import re

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
# PostgreSQL 데이터베이스 이름 (security/target_registry.DATABASE_RE 와 같은 규칙: 접속 문자열에 들어간다)
DATABASE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$-]{0,62}$")


def _ident(v) -> bool:
    return isinstance(v, str) and bool(IDENT.match(v)) and len(v) <= 63


def _pos_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v < 2**31


def _database(v) -> bool:
    return isinstance(v, str) and bool(DATABASE.match(v))


# 없어도 되는 인자. PostgreSQL 서버 하나에는 데이터베이스가 여럿 있고 한 접속은 그중 하나의 테이블만 본다:
#   테이블 · 인덱스 조치는 그 테이블이 있는 데이터베이스에서 실행해야 한다. 없으면 postgres 다 (전과 같다).
OPTIONAL_PARAMS = frozenset({"database"})
_PG_DATABASE = {"database": (_database, "테이블이 있는 데이터베이스 (postgres 가 아닐 때만 적는다. 조사에서 확인한 값)")}


def _with_database(base):
    """guard_params: database 가 있으면 승인 대상에 넣는다 (없으면 전과 같은 모양 → 해시도 전과 같다)."""
    return lambda p: {**base(p), **({"database": p["database"]} if p.get("database") else {})}


# 인자 스키마: 이름 → (검증 함수, 설명)
_SCHEMA_TABLE = {"schema": (_ident, "스키마 이름"), "table": (_ident, "테이블 이름")}

ACTIONS: dict[str, dict] = {
    # ── Aurora PostgreSQL ──
    "PG_ANALYZE": {
        "engine": "postgresql", "policy_action": "ANALYZE", "risk": "LOW", "executable": True,
        "title": "ANALYZE <schema>.<table> (통계 갱신)",
        "params": {**_SCHEMA_TABLE, **_PG_DATABASE},
        "guard_params": _with_database(lambda p: {"schema": p["schema"], "table": p["table"]}),
    },
    "PG_VACUUM_ANALYZE": {
        "engine": "postgresql", "policy_action": "VACUUM_ANALYZE", "risk": "LOW", "executable": True,
        "title": "VACUUM (ANALYZE) <schema>.<table> (dead tuple 회수, 잠금 없음)",
        "params": {**_SCHEMA_TABLE, **_PG_DATABASE},
        "guard_params": _with_database(lambda p: {"schema": p["schema"], "table": p["table"]}),
    },
    "PG_REINDEX_CONCURRENTLY": {
        "engine": "postgresql", "policy_action": "REINDEX_CONCURRENTLY", "risk": "MEDIUM", "executable": True,
        "title": "REINDEX INDEX CONCURRENTLY <index_name>",
        "params": {"index_name": (_ident, "인덱스 이름"), **_PG_DATABASE},
        "guard_params": _with_database(lambda p: {"index_name": p["index_name"]}),
    },
    "PG_TERMINATE_BACKEND": {
        "engine": "postgresql", "policy_action": "KILL_SESSION", "risk": "HIGH", "executable": True,
        "title": "pg_terminate_backend(<pid>) (세션 종료, 진행 중 트랜잭션 롤백)",
        "params": {"pid": (_pos_int, "backend PID (조사에서 확인한 값)")},
        "guard_params": lambda p: {"pid": p["pid"]},
    },
    "PG_CREATE_INDEX_CONCURRENTLY": {
        # OPEN-09: 시나리오 테이블 소유자(workshop_loadgen) 권한이 없어 실행 불가 → 사람 절차로만
        "engine": "postgresql", "policy_action": "CREATE_INDEX_CONCURRENTLY", "risk": "MEDIUM", "executable": False,
        "title": "CREATE INDEX CONCURRENTLY (실행 권한 미결정 OPEN-09: 사람 절차)",
        "params": {"schema": (_ident, "스키마"), "table": (_ident, "테이블"), "index_name": (_ident, "인덱스 이름"),
                   "columns": (lambda v: isinstance(v, list) and 0 < len(v) <= 8 and all(_ident(c) for c in v), "컬럼 목록")},
        "guard_params": lambda p: {"schema": p["schema"], "table": p["table"], "columns": list(p["columns"]),
                                   "index_name": p["index_name"], "concurrently": True},
    },
    # ── Aurora MySQL ──
    "MY_ANALYZE_TABLE": {
        "engine": "mysql", "policy_action": "ANALYZE_TABLE", "risk": "LOW", "executable": True,
        "title": "ANALYZE TABLE <schema>.<table>",
        "params": _SCHEMA_TABLE,
        "guard_params": lambda p: {"schema": p["schema"], "table": p["table"]},
    },
    "MY_OPTIMIZE_TABLE": {
        "engine": "mysql", "policy_action": "OPTIMIZE_TABLE", "risk": "HIGH", "executable": True,
        "title": "OPTIMIZE TABLE <schema>.<table> (테이블 재구성, 대형 테이블은 오래 걸림)",
        "params": _SCHEMA_TABLE,
        "guard_params": lambda p: {"schema": p["schema"], "table": p["table"]},
    },
    "MY_ADD_INDEX_INPLACE": {
        "engine": "mysql", "policy_action": "ALTER_ADD_INDEX_INPLACE", "risk": "MEDIUM", "executable": True,
        "title": "CREATE INDEX ... ALGORITHM=INPLACE, LOCK=NONE",
        "params": {"schema": (_ident, "스키마"), "table": (_ident, "테이블"), "index_name": (_ident, "인덱스 이름"),
                   "columns": (lambda v: isinstance(v, list) and 0 < len(v) <= 8 and all(_ident(c) for c in v), "컬럼 목록")},
        "guard_params": lambda p: {"schema": p["schema"], "table": p["table"], "index_name": p["index_name"],
                                   "columns": list(p["columns"]), "unique": False},
    },
    "MY_KILL_BLOCKING": {
        "engine": "mysql", "policy_action": "KILL_SESSION", "risk": "HIGH", "executable": True,
        "title": "KILL <thread_id> (다른 세션을 막고 있는 연결만, 실행 직전 재확인)",
        "params": {"thread_id": (_pos_int, "processlist id (조사에서 확인한 값)")},
        "guard_params": lambda p: {"thread_id": p["thread_id"]},
    },
}

# action_policy.yaml CRITICAL 과 같은 범주 → 계획에 있으면 제외 (FR-GATE-02)
BLOCKED_KEYWORDS = ("DROP", "TRUNCATE", "ALTER TABLE", "DELETE", "UPDATE ", "GRANT", "REVOKE", "SHUTDOWN", "FAILOVER",
                    "REBOOT", "VACUUM FULL")

HUMAN = "HUMAN_PROCEDURE"


def normalize_params(action: str, params: dict) -> dict:
    """모델이 값의 모양만 다르게 쓴 경우를 고친다. 그 외 값은 그대로 두고 검증에서 거른다.

    - 정수 인자를 문자열("123")로 쓴 경우 → 정수
    - 인덱스 컬럼 목록을 문자열("a" 또는 "a, b")로 쓴 경우 → 목록. 각 이름은 뒤의 검증이 식별자 규칙으로 다시 확인한다.
    """
    if not isinstance(params, dict) or action not in ACTIONS:
        return params
    out = dict(params)
    if "database" in out and out["database"] in (None, ""):
        del out["database"]          # 비워 둔 것은 "기본 데이터베이스" 다: 없는 것과 같게 한다
    for name, (check, _) in ACTIONS[action]["params"].items():
        v = out.get(name)
        if check is _pos_int and isinstance(v, str) and v.isdigit():
            out[name] = int(v)
        elif name == "columns" and isinstance(v, str) and v.strip():
            out[name] = [c.strip() for c in v.split(",") if c.strip()]
    return out


def validate_params(action: str, params: dict) -> list[str]:
    spec = ACTIONS[action]["params"]
    errors = []
    if not isinstance(params, dict):
        return ["params 는 객체여야 합니다"]
    extra = sorted(set(params) - set(spec))
    if extra:
        errors.append(f"허용되지 않는 인자: {extra}")
    for name, (check, _) in spec.items():
        if name not in params:
            if name not in OPTIONAL_PARAMS:
                errors.append(f"인자 누락: {name}")
        elif not check(params[name]):
            errors.append(f"인자 형식 오류: {name}={params[name]!r}")
    return errors


def catalog_for(engine: str) -> list[dict]:
    """Planner 에 보여 줄 엔진별 카탈로그 (실행 가능 여부 포함)."""
    return [{"action": k, "title": v["title"], "risk": v["risk"], "executable": v["executable"],
             "params": {n: d for n, (_, d) in v["params"].items()}}
            for k, v in ACTIONS.items() if v["engine"] == engine]


def params_hash(action: str, db_identifier: str, params: dict | None) -> str:
    """security/action_guard.params_hash 와 같은 계산 (build.py 가 두 구현이 같은지 검사)."""
    import hashlib
    import json
    raw = json.dumps({"a": action.upper(), "t": db_identifier, "p": params or {}},
                     sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
